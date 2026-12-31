package worker

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	jsonv1 "encoding/json"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/netip"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	stepTime       = 3 * time.Second // for one connect, one TLS handshake, one read or one write
	maxReply       = 16 << 20
	maxReplyLine   = 64 << 10
	maxHeaderLines = 100 // with the empty line at the end
)

var (
	statusLine = regexp.MustCompile(`^HTTP/\S*\s+([1-9][0-9]{2})(?:\s|$)`)
	headerLine = regexp.MustCompile(`^([!-9;-~]*):([^\r\n]*)`)

	// Every code that a server may name in an error, with its status.
	errorStatus = map[string]int{
		"UNAUTHENTICATED":         401,
		"SESSION_FORBIDDEN":       403,
		"CSRF_FORBIDDEN":          403,
		"LOGIN_RATE_LIMITED":      429,
		"ROOM_FORBIDDEN":          403,
		"STATE_KEY_FORBIDDEN":     403,
		"NOT_FOUND":               404,
		"BINDING_CONFLICT":        409,
		"ROOM_CONFLICT":           409,
		"ROLE_CONFLICT":           409,
		"STALE_INSTANCE":          409,
		"NOT_JOINED":              409,
		"AMBIGUOUS_CONNECTION":    409,
		"IDEMPOTENCY_CONFLICT":    409,
		"CONSULTATION_LIMIT":      409,
		"DELIVERY_DISABLED":       403,
		"DELIVERY_BLOCKED":        409,
		"DELIVERY_INELIGIBLE":     409,
		"DELIVERY_IN_FLIGHT":      409,
		"DELIVERY_BATCH_CONFLICT": 409,
		"DELIVERY_CLOSED":         409,
		"DELIVERY_EXHAUSTED":      409,
		"DELIVERY_BACKOFF":        409,
		"WAKE_LIMIT":              429,
		"INSTANCE_LIMIT":          429,
		"REGISTRATION_LIMIT":      429,
		"PUBLICATION_LIMIT":       429,
		"MESSAGE_EXPIRED":         410,
		"CURSOR_EXPIRED":          410,
		"INVALID_REQUEST":         422,
		"INVALID_RECIPIENT":       422,
		"INVALID_CURSOR":          422,
	}

	// errRejected: the server answered, but not with an HTTP reply that this client accepts.
	errRejected = errors.New("rejected reply")
	// errInvalid: the reply is complete, or too large, and its content is not the service's.
	errInvalid = errors.New("invalid reply")
)

// unansweredError is the code of a request that got no status, or a 5xx: it may have been applied, and nothing says
// that it was not. Any other reply is an answer, also one that is cut after its status or that breaks the protocol.
type unansweredError struct{ codeError }

func (e unansweredError) Unwrap() error { return e.codeError }

// client sends the requests of one worker to the addresses that its join resolved. It is the Client of
// agent_chat/client.py: one connection for each request, and no repeat, redirect or proxy. It is not a
// net/http.Transport, because that one can send a request again by itself.
type client struct {
	secure    bool
	host      string // without brackets; TLS verifies this name
	authority string // the Host header
	addresses []netip.AddrPort
	roots     *x509.CertPool // nil: those of the system, which Go reads once in a process on Linux
}

// resolveOrigin looks the host up once, before ctx ends. This is the resolver of Go, which reads the hosts file and
// asks the DNS servers of the system. In a static program on Linux it runs no NSS module, unlike Python.
func resolveOrigin(ctx context.Context, origin string) (*client, error) {
	parsed, err := url.Parse(origin)
	if err != nil || !validOrigin(origin) {
		return nil, codeError("INVALID_ORIGIN")
	}
	c := &client{host: parsed.Hostname(), authority: strings.TrimSuffix(parsed.Host, ":"+parsed.Port())}
	port := uint64(80)
	if parsed.Scheme == "https" {
		c.secure, port = true, 443
	}
	standard := port
	if parsed.Port() != "" {
		if port, err = strconv.ParseUint(parsed.Port(), 10, 16); err != nil {
			return nil, codeError("INVALID_ORIGIN")
		}
	}
	if port != standard { // as http.client: the number, without a zero before it, and only when it is not the standard one
		c.authority += ":" + strconv.FormatUint(port, 10)
	}
	found, err := net.DefaultResolver.LookupNetIP(ctx, "ip", c.host)
	if err != nil || len(found) == 0 {
		return nil, codeError("TRANSPORT_UNAVAILABLE")
	}
	for _, address := range found {
		c.addresses = append(c.addresses, netip.AddrPortFrom(address.Unmap(), uint16(port)))
	}
	return c, nil
}

// call is one request. ctx ends it as a failed connection, for the time limit or the stop of the worker; deadline ends
// it as CLI_INTERRUPTED.
type call struct {
	path, token    string
	payload        map[string]any // nil makes it a GET, any other a POST
	joinNames      bool           // a join asks for the names of its room and session
	keyDigest      string         // of the connection key, for a join
	idempotencyKey string
	invalid        codeError     // the code of a 2xx that breaks the protocol, for a caller that tolerates an outage
	deadline       time.Time     // zero: only ctx ends the request
	submit         time.Duration // send only while this much is left before the deadline
}

func (q call) left() time.Duration {
	if q.deadline.IsZero() {
		return math.MaxInt64
	}
	return time.Until(q.deadline)
}

// stepEnd is the end of a step that starts now.
func (q call) stepEnd() time.Time { return time.Now().Add(min(stepTime, q.left())) }

type reply struct {
	submitted   bool
	status      int // 0: the server gave none
	contentType string
	body        []byte
}

// request returns the object of a 200. Each number in it is a json.Number, so it keeps every digit. An error is a
// codeError, inside an unansweredError when the request got no answer.
func (c *client) request(ctx context.Context, q call) (map[string]any, error) {
	r, err := c.exchange(ctx, q)
	if refused, ok := errors.AsType[codeError](err); ok {
		return nil, refused
	}
	var result map[string]any
	if err == nil {
		result, err = r.decode()
	}
	either := func(post, get codeError) codeError {
		if r.submitted {
			return post
		}
		return get
	}
	broken := errors.Is(err, errInvalid) || err == nil && r.status != 200
	switch kind := r.status / 100; {
	case kind == 3: // the destination is never read, nor given a credential
		return nil, either("REQUEST_UNCERTAIN", "REDIRECT_REFUSED")
	case q.left() <= 0:
		return nil, codeError("CLI_INTERRUPTED")
	case kind == 2 && broken && q.invalid != "":
		return nil, q.invalid
	case err != nil:
		code := either("REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE")
		if kind == 5 || r.status == 0 && !errors.Is(err, errRejected) {
			return nil, unansweredError{code}
		}
		return nil, code
	case r.status == 200:
		return result, nil
	}
	detail, _ := result["error"].(map[string]any)
	code, _ := detail["code"].(string)
	switch {
	case errorStatus[code] == r.status:
		return nil, codeError(code)
	case r.status >= 600:
		return nil, either("REQUEST_UNCERTAIN", "SERVICE_UNAVAILABLE")
	case r.status >= 500:
		return nil, unansweredError{either("REQUEST_UNCERTAIN", "SERVICE_UNAVAILABLE")}
	}
	return nil, either("REQUEST_UNCERTAIN", "HTTP_REFUSED")
}

// exchange sends the request on its own connection and reads the reply. A codeError means that nothing was sent.
func (c *client) exchange(ctx context.Context, q call) (r reply, err error) {
	message, err := c.message(q)
	if err != nil {
		return r, err
	}
	if q.left() <= 0 {
		return r, codeError("CLI_INTERRUPTED")
	}
	tcp, err := c.connect(ctx, q.deadline)
	if err != nil {
		return r, err
	}
	defer tcp.Close() // everything was read or given up, so an error here changes nothing
	defer context.AfterFunc(ctx, func() { tcp.Close() })()
	conn := net.Conn(tcp)
	if c.secure {
		if err := tcp.SetDeadline(q.stepEnd()); err != nil {
			return r, err
		}
		secure := tls.Client(tcp, &tls.Config{ServerName: c.host, RootCAs: c.roots})
		if err := secure.HandshakeContext(ctx); err != nil {
			return r, err
		}
		conn = secure
	}
	if left := q.left(); left <= 0 || left < q.submit {
		return r, codeError("CLI_INTERRUPTED")
	}
	if err := ctx.Err(); err != nil { // a connection can succeed after the end of ctx
		return r, err
	}
	if err := conn.SetWriteDeadline(q.stepEnd()); err != nil {
		return r, err
	}
	r.submitted = q.payload != nil
	if _, err := conn.Write(message); err != nil {
		return r, err
	}
	err = r.read(bufio.NewReaderSize(stepReader{conn, q}, maxReplyLine))
	return r, err
}

// message is the whole request. Python sends the same lines in the same order.
func (c *client) message(q call) ([]byte, error) {
	if !hex64Pattern.MatchString(q.token) {
		return nil, codeError("UNAUTHENTICATED")
	}
	if strings.ContainsFunc(q.path+q.keyDigest+q.idempotencyKey, func(r rune) bool { return r <= 32 || r >= 127 }) {
		return nil, codeError("INVALID_REQUEST")
	}
	var out bytes.Buffer
	line := func(name, value string) {
		if value != "" {
			out.WriteString(name + ": " + value + "\r\n")
		}
	}
	method, length, contentType, joinNames := "GET", "", "", ""
	if q.joinNames {
		joinNames = "1"
	}
	var body []byte
	if q.payload != nil {
		var err error
		if body, err = json.Marshal(q.payload); err != nil {
			return nil, codeError("INVALID_REQUEST")
		}
		method, length, contentType = "POST", strconv.Itoa(len(body)), "application/json"
	}
	fmt.Fprintf(&out, "%s %s HTTP/1.1\r\n", method, q.path)
	line("Host", c.authority)
	line("Accept-Encoding", "identity")
	line("Content-Length", length)
	line("Agent-Chat-Join-Names", joinNames)
	line("Agent-Chat-Connection-Key-Digest", q.keyDigest)
	line("Authorization", "Bearer "+q.token)
	line("Accept", "application/json")
	line("Content-Type", contentType)
	line("Idempotency-Key", q.idempotencyKey)
	out.WriteString("\r\n")
	out.Write(body)
	return out.Bytes(), nil
}

// connect tries each address in order and never looks a name up.
func (c *client) connect(ctx context.Context, deadline time.Time) (*net.TCPConn, error) {
	last := errors.New("no address")
	for _, address := range c.addresses {
		dialer := net.Dialer{Timeout: stepTime, Deadline: deadline}
		conn, err := dialer.DialTCP(ctx, "tcp", netip.AddrPort{}, address)
		if err == nil {
			return conn, nil
		}
		last = err
	}
	return nil, last
}

// stepReader gives each read its own time limit.
type stepReader struct {
	conn net.Conn
	call call
}

func (s stepReader) Read(p []byte) (int, error) {
	if err := s.conn.SetReadDeadline(s.call.stepEnd()); err != nil {
		return 0, err
	}
	n, err := s.conn.Read(p)
	if err == io.ErrUnexpectedEOF {
		err = io.EOF // TLS that ends without its close message, which Python takes for a plain end
	}
	return n, err
}

// read parses one reply as http.client does, with its limits. It sets the status only when the headers were read too.
// Of a redirect it reads no body.
func (r *reply) read(from *bufio.Reader) error {
	status := 100
	var headers []string
	for status == 100 { // an interim reply, which another one follows
		var err error
		if status, err = readStatus(from); err != nil {
			return err
		}
		if headers, err = readHeaders(from); err != nil {
			return err
		}
	}
	length := int64(math.MaxInt64) // also for a body that ends with the connection
	framed, chunked := false, false
	var contentTypes []string
	seen := map[string]bool{}
	for _, line := range headers {
		if line[0] == ' ' || line[0] == '\t' {
			continue // the rest of a folded header, of which this client needs none
		}
		header := headerLine.FindStringSubmatch(line)
		if header == nil {
			break // Python takes no header after such a line
		}
		name, value := strings.ToLower(header[1]), strings.TrimSpace(header[2])
		switch {
		case name == "content-type":
			contentTypes = append(contentTypes, value)
		case seen[name]: // the first one counts
		case name == "transfer-encoding":
			chunked = strings.EqualFold(value, "chunked")
		case name == "content-length":
			number, err := strconv.ParseInt(value, 10, 64) // http.client, too, takes any other value as no length
			if number >= 0 && (err == nil || errors.Is(err, strconv.ErrRange)) {
				length, framed = number, true
			}
		}
		seen[name] = true
	}
	if status < 200 || status == 204 {
		length, framed = 0, true
	}
	r.status, r.contentType = status, strings.Join(contentTypes, ", ")
	if status/100 == 3 {
		return nil
	}
	var body bytes.Buffer
	// take reads up to one byte more than the limit, which shows that the body is too large.
	take := func(size int64) error {
		_, err := io.CopyN(&body, from, min(size, int64(maxReply+1-body.Len())))
		if body.Len() > maxReply {
			return errInvalid
		}
		return err
	}
	var err error
	if chunked {
		err = readChunks(from, take)
	} else if err = take(length); err == io.EOF && !framed {
		err = nil
	}
	r.body = body.Bytes()
	return err
}

// readStatus returns the status of a status line. The end of the connection before a whole status is
// io.ErrUnexpectedEOF: no answer.
func readStatus(from *bufio.Reader) (int, error) {
	line, err := readLine(from)
	if err != nil {
		return 0, err
	}
	found := statusLine.FindStringSubmatch(line)
	if found == nil && !strings.HasSuffix(line, "\n") {
		return 0, io.ErrUnexpectedEOF
	}
	if found == nil || !strings.HasPrefix(line, "HTTP/1.") {
		return 0, errRejected
	}
	return strconv.Atoi(found[1])
}

func readHeaders(from *bufio.Reader) ([]string, error) {
	var lines []string
	for range maxHeaderLines {
		line, err := readLine(from)
		if err != nil || emptyLine(line) {
			return lines, err
		}
		lines = append(lines, line)
	}
	return nil, errRejected
}

// emptyLine reports whether a line ends the headers or the trailers. The end of the connection does so too.
func emptyLine(line string) bool { return line == "\r\n" || line == "\n" || line == "" }

func readChunks(from *bufio.Reader, take func(int64) error) error {
	for {
		line, err := readLine(from)
		if err != nil {
			return err
		}
		digits, _, _ := strings.Cut(line, ";")
		size, err := strconv.ParseInt(strings.TrimSpace(digits), 16, 64)
		if err != nil || size < 0 {
			return errRejected
		}
		if size == 0 {
			for !emptyLine(line) { // the trailers
				if line, err = readLine(from); err != nil {
					return err
				}
			}
			return nil
		}
		if err := take(size); err != nil {
			return err
		}
		// Like http.client, this checks only that two bytes are there.
		if _, err := from.Discard(len("\r\n")); err != nil {
			return err
		}
	}
}

// readLine returns a line with its end. The end of the connection gives what is left, without an error.
func readLine(from *bufio.Reader) (string, error) {
	line, err := from.ReadSlice('\n')
	switch err {
	case bufio.ErrBufferFull:
		return "", errRejected
	case io.EOF:
		return string(line), nil
	}
	return string(line), err
}

// decode returns the JSON object of a complete reply.
func (r *reply) decode() (map[string]any, error) {
	kind, _, _ := strings.Cut(r.contentType, ";")
	if !strings.EqualFold(strings.TrimSpace(kind), "application/json") {
		return nil, errInvalid
	}
	return decodeObject(r.body)
}

// decodeObject decodes a JSON object. Each number in it is a json.Number. The last of two equal names counts.
func decodeObject(raw []byte) (map[string]any, error) {
	var value any
	numbers := json.UnmarshalFromFunc(func(from *jsontext.Decoder, value *any) error {
		*value = nil // not the value of an earlier equal name
		if from.PeekKind() == '0' {
			*value = jsonv1.Number("") // the type to decode into
		}
		return errors.ErrUnsupported
	})
	if json.Unmarshal(raw, &value, json.WithUnmarshalers(numbers), jsontext.AllowDuplicateNames(true)) != nil {
		return nil, errInvalid
	}
	object, ok := value.(map[string]any)
	if !ok {
		return nil, errInvalid
	}
	return object, nil
}
