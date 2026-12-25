package receiver

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	maxLine      = 64 * 1024
	maxPathBytes = 100
)

var (
	errPath    = errors.New("CHAT_SOCKET_PATH")
	errRunning = errors.New("CHAT_RECEIVER_RUNNING")
	errUnsafe  = errors.New("CHAT_SOCKET_UNSAFE")
)

func socketPath(directory, session string) (string, error) {
	path := filepath.Join(directory, "claude-"+digest(session)[:16]+".sock")
	if len(path) > maxPathBytes {
		return "", errPath
	}
	return path, nil
}

func privateDirectory(path string) bool {
	var info syscall.Stat_t
	return syscall.Lstat(path, &info) == nil && info.Mode&syscall.S_IFMT == syscall.S_IFDIR &&
		int(info.Uid) == os.Geteuid() && info.Mode&0o777 == 0o700
}

// Link is one socket as an ordered stream of JSON objects.
type Link struct {
	conn  *net.UnixConn
	mu    sync.Mutex
	queue []object
	wake  chan struct{}
	done  chan struct{} // closed when the peer has gone or a line was malformed
}

func newLink(conn *net.UnixConn) *Link {
	l := &Link{conn: conn, wake: make(chan struct{}, 1), done: make(chan struct{})}
	go l.read()
	return l
}

func (l *Link) read() {
	defer close(l.done)
	defer l.conn.Close()
	reader := bufio.NewReaderSize(l.conn, 1024)
	var line []byte
	for {
		part, err := reader.ReadSlice('\n')
		line = append(line, part...)
		if len(line) > maxLine+1 || err != nil && err != bufio.ErrBufferFull {
			return
		}
		if err != nil {
			continue
		}
		var value object
		if json.Unmarshal(line, &value) != nil || value == nil {
			return
		}
		line = nil
		l.mu.Lock()
		l.queue = append(l.queue, value)
		l.mu.Unlock()
		select {
		case l.wake <- struct{}{}:
		default:
		}
	}
}

func (l *Link) closed() bool {
	select {
	case <-l.done:
		return true
	default:
		return false
	}
}

func (l *Link) send(value object) bool {
	raw, err := json.Marshal(value)
	if err != nil || l.closed() {
		return false
	}
	_, err = l.conn.Write(append(raw, '\n'))
	return err == nil
}

// next returns nil on close or timeout.
func (l *Link) next(ms float64) object {
	timer := time.NewTimer(millis(max(ms, 1)))
	defer timer.Stop()
	for {
		closed := l.closed() // before the queue: a frame that came before the close is still read
		l.mu.Lock()
		if len(l.queue) > 0 {
			value := l.queue[0]
			l.queue = l.queue[1:]
			l.mu.Unlock()
			return value
		}
		l.mu.Unlock()
		if closed {
			return nil
		}
		select {
		case <-l.wake:
		case <-l.done:
		case <-timer.C:
			return nil
		}
	}
}

// close ends the writing side only. The reader closes the socket at the peer's end: a full close with unread data would
// reset the peer before it has read the last reply.
func (l *Link) close() { l.conn.CloseWrite() }

func millis(ms float64) time.Duration { return time.Duration(ms * float64(time.Millisecond)) }

func dial(path string, ms float64) (*Link, error) {
	conn, err := net.DialTimeout("unix", path, millis(ms))
	if err != nil {
		return nil, err
	}
	return newLink(conn.(*net.UnixConn)), nil
}

// The bind lock and its takeover rule are those of lib/ipc-core.js, so a Node receiver and a Go one exclude each other.
func holderGone(line string) bool {
	parts := strings.Split(line, " ")
	if len(parts) != 3 || parts[1] == "" || parts[2] == "" {
		return false
	}
	pid, err := strconv.Atoi(parts[0])
	if err != nil || pid <= 1 {
		return false
	}
	if !ownerAlive(pid) {
		return true
	}
	current := processStartTime(pid)
	return parts[1] != "-" && current != "" && current != parts[1]
}

func retireLock(path string) bool {
	seen, err := os.ReadFile(path)
	if err != nil {
		return errors.Is(err, os.ErrNotExist)
	}
	if !holderGone(string(seen)) {
		return false
	}
	retired := path + ".retired-" + digest(string(seen))[:16]
	if err := os.Link(path, retired); err != nil {
		return errors.Is(err, os.ErrNotExist)
	}
	if again, err := os.ReadFile(retired); err == nil && string(again) == string(seen) {
		os.Remove(path)
	}
	os.Remove(retired)
	return true
}

func takeBindLock(path string) bool {
	start := processStartTime(os.Getpid())
	if start == "" {
		start = "-"
	}
	temporary := path + "." + uuid4()
	file, err := os.OpenFile(temporary, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return false
	}
	defer os.Remove(temporary)
	_, err = file.WriteString(strconv.Itoa(os.Getpid()) + " " + start + " " + uuid4())
	if file.Close() != nil || err != nil {
		return false
	}
	for range 3 {
		if err := os.Link(temporary, path); err == nil {
			return true
		} else if !errors.Is(err, os.ErrExist) || !retireLock(path) {
			return false
		}
	}
	return false
}

// serve binds the session's socket and runs one handler per connection. The returned function removes the public path,
// only while it is still this listener's file, and then stops listening.
func serve(path string, handler func(object, *Link)) (func(), error) {
	gate := path + ".bind"
	if !takeBindLock(gate) {
		return nil, errRunning
	}
	defer os.Remove(gate)
	var existing syscall.Stat_t
	if err := syscall.Lstat(path, &existing); err == nil {
		if existing.Mode&syscall.S_IFMT != syscall.S_IFSOCK || int(existing.Uid) != os.Geteuid() {
			return nil, errUnsafe
		}
		link, err := dial(path, 500)
		if err == nil {
			link.conn.Close()
		}
		// Only a refused connection, or a path that went, proves that the listener is gone.
		if !errors.Is(err, syscall.ECONNREFUSED) && !errors.Is(err, syscall.ENOENT) {
			return nil, errRunning
		}
		os.Remove(path)
	} else if err != syscall.ENOENT {
		return nil, err
	}
	var name [6]byte
	rand.Read(name[:])
	bound := filepath.Join(filepath.Dir(path), hex.EncodeToString(name[:]))
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: bound, Net: "unix"})
	if err != nil {
		return nil, err
	}
	listener.SetUnlinkOnClose(false)
	defer os.Remove(bound)
	var own syscall.Stat_t
	err = os.Chmod(bound, 0o600)
	if err == nil {
		err = os.Link(bound, path)
	}
	if err == nil {
		err = syscall.Lstat(path, &own)
	}
	if err != nil {
		listener.Close()
		return nil, err
	}
	go func() {
		for {
			conn, err := listener.AcceptUnix()
			if errors.Is(err, net.ErrClosed) {
				return
			}
			if err != nil {
				time.Sleep(50 * time.Millisecond)
				continue
			}
			go func() {
				link := newLink(conn)
				if first := link.next(5000); first != nil {
					handler(first, link)
				}
				link.close()
			}()
		}
	}()
	return func() {
		if takeBindLock(gate) {
			var now syscall.Stat_t
			if syscall.Lstat(path, &now) == nil && now.Dev == own.Dev && now.Ino == own.Ino {
				os.Remove(path)
			}
			os.Remove(gate)
		}
		// A client that connected just before the path went may still wait in the backlog.
		time.AfterFunc(50*time.Millisecond, func() { listener.Close() })
	}, nil
}
