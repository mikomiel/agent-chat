package receiver

import (
	"bufio"
	"bytes"
	"cmp"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/jsontext"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
	"uuid"

	"github.com/mikomiel/sessionyard/internal/local"
)

// This file is the wake of an idle Antigravity session: integrations/antigravity/lib/wake.js, and lines 343-378 of its
// receiver.js. The model runs a waiter in the background, inside the terminal sandbox, and the end of that command starts a
// turn. The sandbox shows a command the system temp directory, but not the state directory and not the plugin. So the wake has
// a second socket and a copy of the waiter there, in a private directory with a random name.
//
// A command in the sandbox can write to that directory. So nothing here runs a file of it, and its content is only compared.

const (
	reconnectTime = 2 * time.Second // longer than the retry of a waiter, and within the reply limit of a stop hook
	refusalWait   = time.Second     // for a stop hook to say that it did not write the request
	offerMaxAge   = 24 * time.Hour  // of a message: DELIVERY_MAX_AGE_SECONDS in agent_chat/models.py

	wakeLockWait  = 2 * time.Second
	wakeLockPause = 10 * time.Millisecond
	wakeLockStale = 30 * time.Second // of a lock without a holder line
	maxTokenBytes = 32
	ttlGrace      = int64(60) // seconds an abandoned arm lease outlives its disconnect limit

	placeWait  = lastEnd + 2*time.Second // for the receiver before this one, which can hold the place until its last end is sent
	placePause = 50 * time.Millisecond

	waiterProgram = "sessionyard-session" // the copy of this program
	waiterScript  = "wait.js"             // the copy of the Node waiter
)

var (
	wakeToken = regexp.MustCompile(`^[0-9a-f]{12}$`)

	errWakeUnsafe = errors.New("CHAT_SOCKET_DIRECTORY")
)

// wake is what the receiver knows about its idle waiters.
type wake struct {
	place   *wakePlace // nil until it is open, and when there is none
	request string     // asks the model for a waiter; "" without a place
	waiters []*link    // those that are connected, the newest last
	poll    *timer     // while one is connected
	woken   map[string]time.Duration
	asked   bool          // the model was asked for a waiter; only a wake clears it
	expired bool          // a waiter retired after a disconnect; the next Stop stays quiet
	opened  time.Duration // when the place was, on the monotonic clock
}

// wakeRequest is the text that asks for a waiter, or "" when none is due.
func (r *receiver) wakeRequest() string {
	if r.joined == nil || r.state() != nativeIdle || r.deliveryOff || len(r.wake.waiters) > 0 || r.wake.asked {
		return ""
	}
	return r.wake.request
}

// openWake opens the place of the wake. Without one there is no wake, and nothing asks for a waiter. It takes the lock.
//
// The receiver before this one gives its two sockets back one after the other, and one with a blocked operation keeps the socket
// of the wake until it exits. So a place that is still in use is tried again for some time.
func (r *receiver) openWake() {
	self, err := os.Executable()
	if err != nil {
		return
	}
	source := wakeSource{
		session: r.sessionID, state: r.directory, temporary: os.TempDir(),
		program:         "/proc/self/exe", // also after an update has replaced the file at its path
		script:          filepath.Join(filepath.Dir(self), "..", "..", "scripts", waiterScript),
		runs:            local.RunsPrograms,
		maxDisconnected: int64(r.idleWaiterMaxDisconnected / time.Second),
	}
	for end := time.Now().Add(placeWait); ; time.Sleep(placePause) {
		place, err := openPlace(source, r.onWaiter)
		if err != nil && (!errors.Is(err, errReceiverRunning) || time.Now().After(end)) {
			return
		}
		if r.takePlace(place) {
			return
		}
	}
}

// takePlace reports that no other try is needed. place is nil when this one failed. It takes the lock.
func (r *receiver) takePlace(place *wakePlace) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		place.close()
		return true
	}
	if place == nil {
		return false
	}
	r.wake.place, r.wake.request, r.wake.opened = place, place.request, r.host.mono()
	if place.expired {
		r.wake.asked, r.wake.expired = true, true
	}
	return true
}

// onWaiter holds one connection of a waiter until it closes. An older one stays: its end would start a turn. It takes the lock.
func (r *receiver) onWaiter(_ jsontext.Value, l *link) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed || hasClosed(l) {
		return
	}
	r.wake.waiters = append(r.wake.waiters, l)
	if r.wake.poll == nil {
		r.wake.poll = r.every(wakePollEvery, r.pollForWaiters)
	}
	if len(r.wake.waiters) == 1 {
		r.reportPassive()
	}
	r.wait(l.closed)
	r.wake.waiters = slices.DeleteFunc(r.wake.waiters, func(other *link) bool { return other == l })
	if len(r.wake.waiters) == 0 {
		r.wake.poll.stop()
		r.wake.poll = nil
		r.reportPassive()
	}
}

// pollForWaiters wakes the newest waiter once for each message that waits. The turn that this starts claims through its own
// hook, so nothing is claimed or settled here.
func (r *receiver) pollForWaiters() {
	ready := func() bool {
		return !r.closed && r.joined != nil && r.state() == nativeIdle && len(r.wake.waiters) > 0
	}
	if r.inflight > 0 || !ready() {
		return
	}
	r.exclusive(func() error {
		now := r.host.mono()
		maps.DeleteFunc(r.wake.woken, func(_ string, at time.Duration) bool { return now-at > offerMaxAge })
		ids, _, _, err := r.readPending(false)
		if err != nil {
			return err
		}
		fresh := slices.DeleteFunc(ids, func(id string) bool { _, known := r.wake.woken[id]; return known })
		if len(fresh) == 0 || !ready() || !r.send(r.wake.waiters[len(r.wake.waiters)-1], "wake") {
			return nil
		}
		r.wake.place.disarmed()
		r.active = r.host.mono() // the turn that this starts must find this receiver
		if r.wake.woken == nil {
			r.wake.woken = map[string]time.Duration{}
		}
		for _, id := range fresh {
			r.wake.woken[id] = r.active
		}
		r.wake.asked, r.wake.expired = false, false
		return nil
	}, true)
}

// wakeSource is what a place is made of.
type wakeSource struct {
	session         string // of the harness
	state           string // the resolved state directory
	temporary       string
	program         string            // the file of this program
	script          string            // scripts/wait.js of the package
	runs            func(string) bool // whether a directory permits programs
	maxDisconnected int64             // seconds of continuous waiter disconnect before it retires; 0 waits forever
}

// wakePlace is the directory, the socket and the waiter of one session.
type wakePlace struct {
	directory, lock string
	listener        *listener
	request         string
	expired         bool // a valid <socket>.expired mark was consumed while opening
	ttl             bool // the waiter can retire after a disconnected time
	maxDisconnected int64
	connected       atomic.Bool // a waiter connected during this place's life
}

// openPlace is openWake in wake.js. All sessions of one state directory share the directory and the waiter in it.
func openPlace(source wakeSource, onWaiter func(jsontext.Value, *link)) (*wakePlace, error) {
	temporary, err := local.TempDirectory(source.temporary)
	if err != nil {
		return nil, err
	}
	place := &wakePlace{
		lock: filepath.Join(source.state, "wake.lock"), ttl: source.maxDisconnected > 0,
		maxDisconnected: source.maxDisconnected,
	}
	for end := time.Now().Add(wakeLockWait); ; time.Sleep(wakeLockPause) {
		err := takeWakeLock(place.lock)
		if err == nil {
			break
		}
		if !errors.Is(err, errReceiverRunning) || time.Now().After(end) {
			return nil, err
		}
	}
	defer os.Remove(place.lock)
	if place.directory, err = wakeDirectory(temporary, source.state); err != nil {
		return nil, err
	}
	pruneExpiredTTLs(place.directory)
	sum := sha256.Sum256([]byte(source.session))
	id := hex.EncodeToString(sum[:])[:12]
	socket := filepath.Join(place.directory, id+".sock")
	if len(socket) > local.MaxSocketPath {
		return nil, errSocketPath
	}
	if source.maxDisconnected <= 0 {
		os.Remove(ttlMarker(socket))
	}
	command, err := source.putWaiter(place.directory, id, socket, source.maxDisconnected)
	if err != nil {
		return nil, err
	}
	place.request = armText(command)
	tracked := func(v jsontext.Value, l *link) {
		place.connected.Store(true)
		place.armed()
		onWaiter(v, l)
	}
	if place.listener, err = listen(socket, tracked); err != nil {
		return nil, err
	}
	place.expired = consumeExpired(socket)
	return place, nil
}

// close stops to listen, and removes the directory when no other session has a socket there. It can be called on nil.
func (p *wakePlace) close() {
	if p == nil {
		return
	}
	p.listener.close(nil)
	if p.ttl && p.connected.Load() {
		p.armed()
	}
	if takeWakeLock(p.lock) != nil { // another session opens or closes, and the directory stays
		return
	}
	defer os.Remove(p.lock)
	pruneExpiredTTLs(p.directory)
	entries, err := os.ReadDir(p.directory)
	if err != nil || slices.ContainsFunc(entries, func(e fs.DirEntry) bool {
		name := e.Name()
		return name != waiterProgram && name != waiterScript
	}) {
		return
	}
	for _, entry := range entries {
		os.Remove(filepath.Join(p.directory, entry.Name()))
	}
	os.Remove(p.directory)
}

// takeWakeLock takes the lock that the Node receivers of the state directory use too. A lock without a holder line, which a
// crash of the host can leave, is replaced after some time.
func takeWakeLock(path string) error {
	return takeLock(path, func(line string) bool {
		if _, _, ok := holderOf(line); ok {
			return holderGone(line)
		}
		info, err := os.Lstat(path) // a lock that came after the line was read is newer
		return err == nil && time.Since(info.ModTime()) > wakeLockStale
	})
}

// wakeDirectory finds or makes the directory. Its name comes from a token in the state directory, so no other user can take it
// before. Run it under the wake lock.
func wakeDirectory(temporary, state string) (string, error) {
	path := filepath.Join(state, "wake.id")
	token, err := readLine(path, func(info fs.FileInfo) bool {
		stat, ok := info.Sys().(*syscall.Stat_t)
		return ok && info.Mode().IsRegular() && info.Mode().Perm()&0o077 == 0 && int(stat.Uid) == os.Geteuid() && stat.Nlink == 1 &&
			info.Size() <= maxTokenBytes
	})
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return "", err
	}
	if token = strings.TrimSpace(token); !wakeToken.MatchString(token) {
		if token, err = writeToken(path); err != nil {
			return "", err
		}
	}
	directory := filepath.Join(temporary, "agent-chat-"+token)
	if err := os.Mkdir(directory, 0o700); err != nil && !errors.Is(err, fs.ErrExist) {
		return "", err
	}
	info, err := os.Lstat(directory)
	if err != nil {
		return "", err
	}
	if stat, ok := info.Sys().(*syscall.Stat_t); !ok || int(stat.Uid) != os.Geteuid() { // another user has the name
		if token, err = writeToken(path); err != nil {
			return "", err
		}
		directory = filepath.Join(temporary, "agent-chat-"+token)
		if err := os.Mkdir(directory, 0o700); err != nil {
			return "", err
		}
	}
	return local.StateDirectory(directory) // the same rule: private, and not a link
}

func writeToken(path string) (string, error) {
	var random [6]byte
	rand.Read(random[:]) // never returns an error
	token := hex.EncodeToString(random[:])
	return token, putFile(path, 0o600, strings.NewReader(token+"\n"))
}

// putFile writes a file under another name and renames it, so nobody sees half of it.
func putFile(path string, mode fs.FileMode, content io.Reader) error {
	temporary := path + "." + uuid.NewV4().String()
	file, err := os.OpenFile(temporary, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	defer os.Remove(temporary) // which is gone after the rename
	_, err = io.Copy(file, content)
	if err = cmp.Or(err, file.Close()); err != nil {
		return err
	}
	return os.Rename(temporary, path)
}

// putWaiter puts the waiter into the directory and returns the command that runs it. The sandbox runs this program when the
// file system of the directory permits that, and otherwise Node with its script.
func (s wakeSource) putWaiter(directory, id, socket string, maxDisconnected ...int64) (command string, err error) {
	var seconds int64
	if len(maxDisconnected) > 0 {
		seconds = maxDisconnected[0]
	}
	if s.runs(directory) {
		path := filepath.Join(directory, waiterProgram)
		command = fmt.Sprintf("%s idle %s", quote(path), quote(socket))
		if seconds > 0 {
			command += fmt.Sprintf(" %d", seconds)
		}
		return command, keepCopy(path, s.program, 0o700)
	}
	path := filepath.Join(directory, waiterScript)
	command = fmt.Sprintf("node %s %s", quote(path), quote(id))
	if seconds > 0 {
		command += fmt.Sprintf(" %d", seconds)
	}
	return command, keepCopy(path, s.script, 0o600)
}

// consumeExpired checks and removes the marker of a retired waiter. It reads nothing from it, and refuses a link, another
// owner, a second name and any content: a command in the sandbox can write to the directory.
func consumeExpired(socket string) bool {
	path := socket + ".expired"
	info, err := os.Lstat(path)
	if err != nil {
		return false
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || int(stat.Uid) != os.Geteuid() || stat.Nlink != 1 || info.Size() != 0 {
		return false
	}
	os.Remove(path)
	os.Remove(ttlMarker(socket))
	return true
}

// ttlMarker is the private file that keeps a wake directory across receiver close while a TTL waiter may still write its
// expiry marker. It is created when a waiter is armed and removed when the handoff is consumed, woken or disabled.
func ttlMarker(socket string) string {
	return strings.TrimSuffix(socket, ".sock") + ".ttl"
}

// armed records that this receiver asked for a TTL waiter. It leaves no file when the waiter has no expiry limit.
func (p *wakePlace) armed() {
	if p == nil || !p.ttl || p.listener == nil {
		return
	}
	expiry := time.Now().Unix() + ttlGrace
	if p.maxDisconnected > 0 && p.maxDisconnected < (1<<62)-expiry {
		expiry += p.maxDisconnected
	}
	_ = putFile(ttlMarker(p.listener.path), 0o600, strings.NewReader(strconv.FormatInt(expiry, 10)+"\n"))
}

// disarmed removes the handoff file once the waiter woke or the limit is off, so the next close can remove the directory.
func (p *wakePlace) disarmed() {
	if p == nil || p.listener == nil {
		return
	}
	os.Remove(ttlMarker(p.listener.path))
}

// pruneExpiredTTLs removes abandoned TTL handoff leases before a close decides whether the directory stays.
func pruneExpiredTTLs(directory string) {
	entries, err := os.ReadDir(directory)
	if err != nil {
		return
	}
	for _, entry := range entries {
		name := entry.Name()
		if !strings.HasSuffix(name, ".ttl") {
			continue
		}
		path := filepath.Join(directory, name)
		if ttlExpired(path) {
			os.Remove(path)
		}
	}
}

// ttlExpired reads a lease without following a link. Any unreadable or malformed marker counts as expired.
func ttlExpired(path string) bool {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return true
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return true
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || int(stat.Uid) != os.Geteuid() || stat.Nlink != 1 || info.Size() > maxTokenBytes {
		return true
	}
	raw, err := io.ReadAll(io.LimitReader(file, maxTokenBytes+1))
	if err != nil {
		return true
	}
	expiry, err := strconv.ParseInt(strings.TrimSpace(string(raw)), 10, 64)
	return err != nil || time.Now().Unix() > expiry
}

func quote(text string) string { return "'" + strings.ReplaceAll(text, "'", `'\''`) + "'" }

// keepCopy makes path a copy of source. A copy that is good stays: a waiter can run it, and a new file would take the memory of
// the program once more.
func keepCopy(path, source string, mode fs.FileMode) error {
	from, err := os.Open(source)
	if err != nil {
		return err
	}
	defer from.Close()
	if isCopy(path, from, mode) {
		return nil
	}
	if _, err := from.Seek(0, io.SeekStart); err != nil {
		return err
	}
	return putFile(path, mode, from)
}

// isCopy reports that path is a file of this user alone, with this mode and the bytes of source.
func isCopy(path string, source *os.File, mode fs.FileMode) bool {
	// O_NONBLOCK keeps a FIFO from blocking the open before the check for a regular file.
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return false
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return false
	}
	want, err := source.Stat()
	stat, ok := info.Sys().(*syscall.Stat_t)
	if err != nil || !ok || info.Mode() != mode || int(stat.Uid) != os.Geteuid() || stat.Nlink != 1 || info.Size() != want.Size() {
		return false
	}
	const block = 64 << 10
	a, b := bufio.NewReaderSize(file, block), bufio.NewReaderSize(source, block)
	for left := info.Size(); left > 0; {
		n := int(min(left, block))
		one, err := a.Peek(n)
		two, other := b.Peek(n)
		if cmp.Or(err, other) != nil || !bytes.Equal(one, two) {
			return false
		}
		a.Discard(n)
		b.Discard(n)
		left -= int64(n)
	}
	return true
}

// armText (integrations/antigravity/lib/channel.js) asks the model to start the waiter.
func armText(command string) string {
	return strings.Join([]string{
		"SessionYard can wake this idle session only while its waiter runs in the background.",
		"Call run_command once with CommandLine exactly `" + command + "`, IsDaemon true and WaitMsBeforeAsync 500.",
		"Do not set BypassSandbox or NotificationTimeoutSeconds.",
		"Do not change, poll or mention the command. Then end your turn.",
		"When the command ends, a new turn starts: read the new SessionYard messages in it. Start the command again only when you are asked again.",
		"If the command is refused or fails, do not try it again or in another way.",
	}, " ")
}
