package receiver

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"io"
	"io/fs"
	"iter"
	"net"
	"os"
	"path/filepath"
	"sync"
	"syscall"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// This file is the server half of integrations/shared/ipc-core.js: JSON objects, one on each line, over a Unix socket in the
// private state directory. The hooks, which are the clients, stay in JavaScript.

const (
	maxLine   = 64 << 10 // the most bytes of one line, without its newline
	maxQueued = 16       // the most frames that wait for the handler; the protocol sends two

	probeTimeout = 500 * time.Millisecond
	firstTimeout = 5 * time.Second
	acceptPause  = 50 * time.Millisecond // after a failed accept, and the quiet time that ends the backlog at a close
)

var (
	errSocketPath   = errors.New("CHAT_SOCKET_PATH")
	errSocketUnsafe = errors.New("CHAT_SOCKET_UNSAFE")
)

// frames yields each line of the stream that is a JSON object. It ends with the stream, or at the first line that is too long
// or is not an object. Read a frame with local.LikeNode.
func frames(stream io.Reader) iter.Seq[jsontext.Value] {
	return func(yield func(jsontext.Value) bool) {
		reader := bufio.NewReaderSize(stream, 1024)
		var line []byte
		for {
			part, err := reader.ReadSlice('\n')
			line = append(line, part...)
			if len(line) > maxLine+1 || len(line) > maxLine && err != nil {
				return
			}
			if errors.Is(err, bufio.ErrBufferFull) {
				continue
			}
			if err != nil {
				return
			}
			frame := jsontext.Value(line[:len(line)-1])
			if !frame.IsValid(local.LikeNode) || frame.Kind() != '{' || !yield(frame) {
				return
			}
			line = nil
		}
	}
}

// duplex is a connection that can end its writing side alone. The tests use a pipe in memory.
type duplex interface {
	net.Conn
	CloseWrite() error
}

// link is one connection of a hook.
type link struct {
	conn   duplex
	queue  chan jsontext.Value
	closed chan struct{} // closed when the peer has gone, or sent a line that ends the connection
}

// newLink starts the reader of the connection. It runs until the peer closes, also after close, so that a handler sees a peer
// that leaves.
func newLink(conn duplex) *link {
	l := &link{conn: conn, queue: make(chan jsontext.Value, maxQueued), closed: make(chan struct{})}
	go func() {
		defer close(l.queue)
		defer close(l.closed)
		defer conn.Close()
		for frame := range frames(conn) {
			select {
			case l.queue <- frame:
			default: // nobody reads this many frames
				return
			}
		}
	}()
	return l
}

// next returns the next frame, or nil when none comes within the limit or the connection has closed. Frames that came before
// the close are still returned.
func (l *link) next(limit time.Duration) jsontext.Value {
	select {
	case frame := <-l.queue: // a frame that is here wins over a limit that has ended
		return frame
	default:
	}
	timer := time.NewTimer(limit)
	defer timer.Stop()
	select {
	case frame := <-l.queue:
		return frame
	case <-timer.C:
		return nil
	}
}

// send writes one frame. It blocks while the peer is there and does not read.
func (l *link) send(value any) error {
	line, err := json.Marshal(value)
	if err != nil {
		return err
	}
	_, err = l.conn.Write(append(line, '\n'))
	return err
}

// close ends the writing side only, and the reader closes the socket when the peer has closed too. A full close with unread
// data would reset the peer before it has read the last reply. An error means that the connection is already closed.
func (l *link) close() { _ = l.conn.CloseWrite() }

// listener owns the socket of one session.
type listener struct {
	path string
	// replaced tells how the path was free: true when it held a socket that refused a connection, so its listener is dead.
	// False proves nothing about another receiver: the path of a live one can be missing.
	replaced bool

	own    fs.FileInfo // the socket file as this listener made it
	socket *net.UnixListener
	done   chan struct{} // closed when the socket is
	end    sync.Once
}

// listen binds the session's socket and runs one handler for each connection, with its first frame. A socket left by a dead
// receiver is replaced. A live one is never taken over: the error is then errReceiverRunning.
//
// The probe, the unlink and the bind run under the bind lock, so a second receiver finds the first one bound. The path is in a
// directory that the caller has checked: its mode is the only access control that the socket has.
func listen(path string, handle func(first jsontext.Value, l *link)) (*listener, error) {
	var name [6]byte
	rand.Read(name[:]) // never returns an error
	private := filepath.Join(filepath.Dir(path), hex.EncodeToString(name[:]))
	if max(len(path), len(private)) > local.MaxSocketPath {
		return nil, errSocketPath
	}
	gate := path + ".bind"
	if err := takeBindLock(gate); err != nil {
		return nil, err
	}
	defer os.Remove(gate)
	replaced, err := clearPath(path)
	if err != nil {
		return nil, err
	}
	socket, own, err := publish(private, path)
	if err != nil {
		return nil, err
	}
	l := &listener{path: path, replaced: replaced, own: own, socket: socket, done: make(chan struct{})}
	go l.accept(handle)
	return l, nil
}

// clearPath removes the socket of a dead receiver, and reports whether that socket refused a connection. Run it under the bind
// lock.
func clearPath(path string) (refused bool, err error) {
	info, err := os.Lstat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if info.Mode().Type() != fs.ModeSocket || !ok || int(stat.Uid) != os.Geteuid() {
		return false, errSocketUnsafe
	}
	conn, err := net.DialTimeout("unix", path, probeTimeout)
	if err == nil {
		conn.Close() // it was only opened to see that somebody listens
		return false, errReceiverRunning
	}
	// Only a refused connection, or a path that went, proves that the listener is gone. A live receiver can cause any other error.
	refused = errors.Is(err, syscall.ECONNREFUSED)
	if !refused && !errors.Is(err, fs.ErrNotExist) {
		return false, errReceiverRunning
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return false, err
	}
	return refused, nil
}

// publish binds the socket under a private name and links it to the public path, so the path never holds a socket that does
// not listen yet or has another mode. Run it under the bind lock.
func publish(private, path string) (*net.UnixListener, fs.FileInfo, error) {
	socket, err := net.ListenUnix("unix", &net.UnixAddr{Name: private, Net: "unix"})
	if err != nil {
		return nil, nil, err
	}
	socket.SetUnlinkOnClose(false)
	defer os.Remove(private)
	err = os.Chmod(private, 0o600)
	var own fs.FileInfo
	if err == nil {
		own, err = os.Lstat(private)
	}
	if err == nil {
		err = os.Link(private, path)
	}
	if err != nil {
		socket.Close() // nobody could connect to it
		if errors.Is(err, fs.ErrExist) {
			err = errReceiverRunning
		}
		return nil, nil, err
	}
	return socket, own, nil
}

func (l *listener) accept(handle func(jsontext.Value, *link)) {
	defer close(l.done)
	defer l.socket.Close()
	for ending := false; ; {
		if ending {
			l.socket.SetDeadline(time.Now().Add(acceptPause))
		}
		conn, err := l.socket.AcceptUnix()
		switch {
		case err == nil:
			// The connection ends with its peer or its handler, and close does not wait for it: a handler can call close.
			go func() {
				peer := newLink(conn)
				defer peer.close()
				if first := peer.next(firstTimeout); first != nil {
					handle(first, peer)
				}
			}()
		case ending:
			return
		case errors.Is(err, net.ErrClosed): // by abandon
			return
		case errors.Is(err, os.ErrDeadlineExceeded): // set by close
			ending = true
		default: // for example no free file descriptor
			time.Sleep(acceptPause)
		}
	}
}

// close removes the public path and stops listening. Clients that connected before the path went are still served.
//
// The path goes only while it is still this listener's file, and only under the bind lock, so no successor can publish its
// socket between the check and the removal. underLock, if not nil, runs at that point too, before the path goes, and must return. Without the
// lock, close runs neither: a successor may be publishing, and the next listen replaces a dead socket.
func (l *listener) close(underLock func()) {
	l.end.Do(func() {
		gate := l.path + ".bind"
		if takeBindLock(gate) == nil {
			if underLock != nil {
				underLock()
			}
			if now, err := os.Lstat(l.path); err == nil && os.SameFile(l.own, now) {
				os.Remove(l.path)
			}
			os.Remove(gate)
		}
		l.socket.SetDeadline(time.Unix(1, 0)) // wakes accept
	})
	<-l.done
}

// abandon only stops listening. It is for a process that must exit while a call to the same directory blocks, so it takes no
// lock and leaves the path: the next listen replaces the dead socket.
func (l *listener) abandon() { _ = l.socket.Close() } // the process exits, whatever this gives
