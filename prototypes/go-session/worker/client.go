package worker

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	ioTimeout   = 3 * time.Second // one connect, read or write, as the Python socket timeout
	maxResponse = 16 << 20
	maxHeaders  = 100
	// The server closes an idle connection after 5 s (the uvicorn default). A POST that meets that close cannot be
	// told from one that was applied, so an older connection is never used again.
	reuseLimit = 4 * time.Second
)

// Error is a failure with a stable code. Unanswered: the request got no status, or a 5xx.
type Error struct {
	Code       string
	Unanswered bool
}

func (e *Error) Error() string { return e.Code }

func fail(code string) error { return &Error{Code: code} }

var errorStatus = map[string]int{
	"UNAUTHENTICATED": 401, "SESSION_FORBIDDEN": 403, "CSRF_FORBIDDEN": 403, "LOGIN_RATE_LIMITED": 429,
	"ROOM_FORBIDDEN": 403, "STATE_KEY_FORBIDDEN": 403, "NOT_FOUND": 404, "BINDING_CONFLICT": 409,
	"ROOM_CONFLICT": 409, "ROLE_CONFLICT": 409, "STALE_INSTANCE": 409, "NOT_JOINED": 409,
	"AMBIGUOUS_CONNECTION": 409, "IDEMPOTENCY_CONFLICT": 409, "CONSULTATION_LIMIT": 409, "DELIVERY_DISABLED": 403,
	"DELIVERY_BLOCKED": 409, "DELIVERY_INELIGIBLE": 409, "DELIVERY_IN_FLIGHT": 409, "DELIVERY_BATCH_CONFLICT": 409,
	"DELIVERY_CLOSED": 409, "DELIVERY_EXHAUSTED": 409, "DELIVERY_BACKOFF": 409, "WAKE_LIMIT": 429,
	"INSTANCE_LIMIT": 429, "REGISTRATION_LIMIT": 429, "PUBLICATION_LIMIT": 429, "MESSAGE_EXPIRED": 410,
	"CURSOR_EXPIRED": 410, "INVALID_REQUEST": 422, "INVALID_RECIPIENT": 422, "INVALID_CURSOR": 422,
}

func validOrigin(origin string) (*url.URL, error) {
	u, err := url.Parse(origin)
	if err != nil || u.Hostname() == "" || origin != u.Scheme+"://"+strings.ToLower(u.Host) ||
		strings.ContainsFunc(origin, func(r rune) bool { return r <= 32 || r >= 127 }) ||
		(u.Scheme != "https" && u.Scheme != "http") ||
		(u.Scheme == "http" && u.Hostname() != "127.0.0.1" && u.Hostname() != "::1") ||
		(u.Scheme == "https" && u.Port() == "443") || (u.Scheme == "http" && u.Port() == "80") {
		return nil, fail("INVALID_ORIGIN")
	}
	if u.Port() != "" {
		if port, err := strconv.Atoi(u.Port()); err != nil || port < 1 || port > 65535 {
			return nil, fail("INVALID_ORIGIN")
		}
	}
	return u, nil
}

// client is one keep-alive connection to the addresses that the join resolved. It never repeats a POST, which is why it
// is not a net/http.Transport: that one sends a POST with an Idempotency-Key again by itself on a reused connection.
type client struct {
	origin    *url.URL
	addresses []string
	conn      net.Conn // what a request writes to: limit, or TLS over it
	limit     *limited
	tcp       *net.TCPConn
	reader    *bufio.Reader
	idleSince time.Time
	dials     int
}

// resolve looks the host up once; later requests connect only to these addresses.
func (c *client) resolve(ctx context.Context) error {
	port := c.origin.Port()
	if port == "" {
		port = map[string]string{"https": "443", "http": "80"}[c.origin.Scheme]
	}
	found, err := net.DefaultResolver.LookupHost(ctx, c.origin.Hostname())
	if err != nil || len(found) == 0 {
		return fail("TRANSPORT_UNAVAILABLE")
	}
	c.addresses = nil
	for _, address := range found {
		c.addresses = append(c.addresses, net.JoinHostPort(address, port))
	}
	return nil
}

func (c *client) close() {
	if c.conn != nil {
		c.tcp.Close()
	}
	c.conn, c.limit, c.tcp, c.reader = nil, nil, nil, nil
}

// limited gives each read and write its own timeout, inside the deadline of the whole operation.
type limited struct {
	net.Conn
	deadline time.Time
	broken   bool // a read failed with a reset or a timeout. The next read can report a plain EOF, so it is kept here
}

func (l *limited) until() time.Time {
	next := time.Now().Add(ioTimeout)
	if !l.deadline.IsZero() && l.deadline.Before(next) {
		return l.deadline
	}
	return next
}
func (l *limited) Read(p []byte) (int, error) {
	l.Conn.SetReadDeadline(l.until())
	n, err := l.Conn.Read(p)
	l.broken = l.broken || err != nil && err != io.EOF
	return n, err
}
func (l *limited) Write(p []byte) (int, error) {
	l.Conn.SetWriteDeadline(l.until())
	return l.Conn.Write(p)
}

// reusable: young enough, and the peer neither closed it nor sent anything since the last reply.
func (c *client) reusable() bool {
	if c.conn == nil || time.Since(c.idleSince) > reuseLimit || c.reader.Buffered() > 0 {
		return false
	}
	raw, err := c.tcp.SyscallConn()
	if err != nil {
		return false
	}
	quiet := false
	err = raw.Read(func(fd uintptr) bool {
		_, _, err := syscall.Recvfrom(int(fd), make([]byte, 1), syscall.MSG_PEEK|syscall.MSG_DONTWAIT)
		quiet = err == syscall.EAGAIN
		return true
	})
	return err == nil && quiet
}

func (c *client) connect(ctx context.Context, deadline time.Time) error {
	c.close()
	var last error = errors.New("no resolved addresses")
	for _, address := range c.addresses {
		dialer := net.Dialer{Timeout: ioTimeout, Deadline: deadline}
		conn, err := dialer.DialContext(ctx, "tcp", address)
		if err != nil {
			last = err
			continue
		}
		c.dials++
		c.tcp = conn.(*net.TCPConn)
		c.limit = &limited{Conn: conn, deadline: deadline}
		c.conn = c.limit
		c.reader = bufio.NewReader(c.conn)
		return nil
	}
	return last
}

type call struct {
	method, path, token string
	payload             any
	key, digest         string        // the Idempotency-Key and the connection key digest headers
	invalid             string        // the code of a 2xx that breaks the protocol, for a caller that tolerates outages
	deadline            time.Time     // of the whole operation; zero leaves only ctx
	submit              time.Duration // send only while this much of the deadline is left
}

var statusLine = regexp.MustCompile(`^HTTP/\S*[ \t]+([1-9][0-9]{2})(\s|$)`)

// errAnswered marks a reply that the parser rejects after a complete status line: the server did answer.
var errAnswered = errors.New("rejected reply")

// readStatus waits for the status line and leaves it in the reader. An error means that there was no status.
func (c *client) readStatus() (int, error) {
	for size := 1; ; size = c.reader.Buffered() + 1 {
		_, err := c.reader.Peek(size)
		line, _ := c.reader.Peek(c.reader.Buffered())
		complete := bytes.IndexByte(line, '\n') >= 0
		if err == nil && !complete {
			continue
		}
		if !complete && err != io.EOF && err != bufio.ErrBufferFull {
			return 0, err
		}
		if found := statusLine.FindSubmatch(line); found != nil {
			return strconv.Atoi(string(found[1]))
		}
		if complete || err == bufio.ErrBufferFull {
			return 0, errAnswered
		}
		return 0, io.ErrUnexpectedEOF
	}
}

// reply is what one exchange saw; status is 0 when the server gave none.
type reply struct {
	reused    bool
	submitted bool
	status    int
	kind      string
	body      []byte
}

func (c *client) exchange(ctx context.Context, q call) (r reply, err error) {
	keep := false
	defer func() {
		if !keep {
			c.close()
		}
	}()
	if err := ctx.Err(); err != nil {
		return r, err
	}
	r.reused = c.reusable()
	if !r.reused {
		if err := c.connect(ctx, q.deadline); err != nil {
			return r, err
		}
	}
	// Closing the socket is what ends blocked I/O when ctx ends.
	tcp := c.tcp
	watching := context.AfterFunc(ctx, func() { tcp.Close() })
	defer func() { keep = watching() && keep }()
	c.limit.deadline = q.deadline
	if !r.reused && c.origin.Scheme == "https" {
		secure := tls.Client(c.limit, &tls.Config{ServerName: c.origin.Hostname()})
		if err := secure.HandshakeContext(ctx); err != nil {
			return r, err
		}
		c.conn, c.reader = secure, bufio.NewReader(secure)
	}
	var body io.Reader
	if q.payload != nil {
		data, err := json.Marshal(q.payload)
		if err != nil {
			return r, err
		}
		body = bytes.NewReader(data)
	}
	request, err := http.NewRequest(q.method, c.origin.String()+q.path, body)
	if err != nil {
		return r, err
	}
	for name, value := range map[string]string{
		"Authorization": "Bearer " + q.token, "Accept": "application/json",
		"Idempotency-Key": q.key, "Agent-Chat-Connection-Key-Digest": q.digest,
	} {
		if value != "" {
			request.Header.Set(name, value)
		}
	}
	request.Header.Set("User-Agent", "") // none, as the Python client
	if body != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	if !q.deadline.IsZero() && time.Until(q.deadline) < q.submit {
		return r, fail("CLI_INTERRUPTED")
	}
	r.submitted = q.method == "POST"
	if err := request.Write(c.conn); err != nil {
		return r, err
	}
	seen, err := c.readStatus()
	if err != nil {
		return r, err
	}
	response, err := http.ReadResponse(c.reader, request)
	if err != nil {
		if !c.limit.broken { // a reset or a timeout inside the headers counts as no status
			r.status = seen
		}
		return r, err
	}
	r.status = response.StatusCode
	if r.status >= 300 && r.status < 400 {
		return r, nil // never wait for the body of a redirect
	}
	count := 0
	for _, values := range response.Header {
		count += len(values)
	}
	if count > maxHeaders {
		return r, errAnswered
	}
	r.kind = response.Header.Get("Content-Type")
	if r.body, err = io.ReadAll(io.LimitReader(response.Body, maxResponse+1)); err != nil {
		return r, err
	}
	keep = !response.Close && len(r.body) <= maxResponse
	c.idleSince = time.Now()
	return r, nil
}

func (c *client) request(ctx context.Context, q call) (map[string]any, error) {
	spent := func() bool { return !q.deadline.IsZero() && !time.Now().Before(q.deadline) }
	if spent() {
		return nil, fail("CLI_INTERRUPTED")
	}
	r, err := c.exchange(ctx, q)
	var network net.Error
	if err != nil && r.reused && r.status == 0 && q.method == "GET" && ctx.Err() == nil && !spent() &&
		!(errors.As(err, &network) && network.Timeout()) {
		r, err = c.exchange(ctx, q) // the server had closed the kept connection; a read is safe to send again
	}
	either := func(post, get string) string {
		if r.submitted {
			return post
		}
		return get
	}
	success, server := r.status >= 200 && r.status < 300, r.status >= 500 && r.status < 600
	var known *Error
	switch {
	case errors.As(err, &known):
		return nil, known
	case r.status >= 300 && r.status < 400: // the destination is never inspected, nor given a credential
		return nil, fail(either("REQUEST_UNCERTAIN", "REDIRECT_REFUSED"))
	case spent():
		return nil, fail("CLI_INTERRUPTED")
	case err != nil:
		unanswered := server || r.status == 0 && !errors.Is(err, errAnswered)
		return nil, &Error{either("REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE"), unanswered}
	}
	kind, _, _ := strings.Cut(r.kind, ";")
	value, err := Decode(r.body)
	if err != nil || len(r.body) > maxResponse || strings.ToLower(strings.TrimSpace(kind)) != "application/json" {
		if q.invalid != "" && success {
			return nil, fail(q.invalid)
		}
		return nil, &Error{either("REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE"), server}
	}
	if r.status == 200 {
		return value, nil
	}
	if q.invalid != "" && success {
		return nil, fail(q.invalid)
	}
	if detail, ok := value["error"].(map[string]any); ok {
		if code, ok := detail["code"].(string); ok && errorStatus[code] == r.status {
			return nil, fail(code)
		}
	}
	if r.status >= 500 {
		return nil, &Error{either("REQUEST_UNCERTAIN", "SERVICE_UNAVAILABLE"), server}
	}
	return nil, fail(either("REQUEST_UNCERTAIN", "HTTP_REFUSED"))
}
