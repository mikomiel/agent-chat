package worker

import (
	"bufio"
	"context"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"testing/synctest"
	"time"
)

const jsonType = "Content-Type: application/json\r\n"

// complete is a whole reply with a JSON body.
func complete(status int, body string) string {
	return fmt.Sprintf("HTTP/1.1 %d X\r\n%sContent-Length: %d\r\n\r\n%s", status, jsonType, len(body), body)
}

// scripted answers each connection with the same bytes and then ends it.
type scripted struct {
	client   *client
	mu       sync.Mutex
	requests []string // one for each connection
}

func (s *scripted) seen() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.requests
}

// serve ends each connection with "close", "reset" or "hold", which leaves it open until the client closes it.
func serve(t *testing.T, answer, end string) *scripted {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &scripted{client: &client{host: "127.0.0.1", authority: "chat.test",
		addresses: []netip.AddrPort{listener.Addr().(*net.TCPAddr).AddrPort()}}}
	var connections sync.WaitGroup
	connections.Go(func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			connections.Go(func() { s.answer(conn.(*net.TCPConn), answer, end) })
		}
	})
	t.Cleanup(func() {
		listener.Close()
		connections.Wait()
	})
	return s
}

func (s *scripted) answer(conn *net.TCPConn, answer, end string) {
	defer conn.Close()
	var raw strings.Builder
	request, err := http.ReadRequest(bufio.NewReader(io.TeeReader(conn, &raw)))
	if err == nil {
		_, err = io.Copy(io.Discard, request.Body)
	}
	s.mu.Lock()
	s.requests = append(s.requests, raw.String())
	s.mu.Unlock()
	if err != nil {
		return
	}
	io.WriteString(conn, answer) // a client that gave up fails this, which its own result shows
	switch end {
	case "reset":
		conn.SetLinger(0)
		return
	case "close":
		conn.CloseWrite()
	}
	io.Copy(io.Discard, conn)
}

// outcome is what a caller sees of an error: its code, and "?" when the request got no answer.
func outcome(err error) string {
	code, _ := errors.AsType[codeError](err)
	if _, unanswered := errors.AsType[unansweredError](err); unanswered {
		return string(code) + "?"
	}
	return string(code)
}

func get() call  { return call{path: "/v1/x", token: token} }
func post() call { return call{path: "/v1/x", token: token, payload: map[string]any{"a": 1}} }

// The expected codes are the answers of Client.request in agent_chat/client.py to the same bytes.
func TestRequestCodes(t *testing.T) {
	const (
		ok       = `{"ok":true}`
		chunked  = "HTTP/1.1 200 OK\r\n" + jsonType + "Transfer-Encoding: chunked\r\n\r\n"
		noAnswer = "TRANSPORT_UNAVAILABLE? REQUEST_UNCERTAIN?"
		answered = "TRANSPORT_UNAVAILABLE REQUEST_UNCERTAIN"
		redirect = "REDIRECT_REFUSED REQUEST_UNCERTAIN"
		refused  = "HTTP_REFUSED REQUEST_UNCERTAIN"
		failed   = "SERVICE_UNAVAILABLE? REQUEST_UNCERTAIN?"
		invalid  = "INVALID_RESPONSE INVALID_RESPONSE"
	)
	padding := func(lines int) string {
		return strings.Replace(complete(200, ok), "\r\n", "\r\n"+strings.Repeat("X: 1\r\n", lines-3), 1)
	}
	large := func(status, size int) string { return complete(status, `{"a":"`+strings.Repeat("x", size-8)+`"}`) }
	for _, c := range []struct {
		name, reply, end string
		want             string // of a GET and of a POST
		tolerant         string // the same for a caller that names the code of an invalid 2xx; empty: no change
	}{
		{"no reply", "", "close", noAnswer, ""},
		{"no reply, reset", "", "reset", noAnswer, ""},
		{"status cut", "HTTP/1.1 20", "close", noAnswer, ""},
		{"status line cut after the status", "HTTP/1.1 200", "close", answered, invalid},
		{"headers cut", "HTTP/1.1 200 OK\r\nContent-Ty", "close", answered, invalid},
		{"headers cut, 5xx", "HTTP/1.1 503 X\r\nContent-Ty", "close", noAnswer, ""},
		{"headers reset", "HTTP/1.1 200 OK\r\nContent-Ty", "reset", noAnswer, ""},
		{"no HTTP", "SYNTHETIC GARBAGE\r\n\r\n", "close", answered, ""},
		{"HTTP/2", "HTTP/2 200\r\n\r\n", "close", answered, ""},
		{"100 and then nothing", "HTTP/1.1 100 Continue\r\n\r\n", "close", noAnswer, ""},
		{"100 and then the reply", "HTTP/1.1 100 Continue\r\nX: 1\r\n\r\n" + complete(200, ok), "close", " ", ""},

		{"200", complete(200, ok), "close", " ", ""},
		{"200, connection left open", complete(200, ok), "hold", " ", ""},
		{"200 with a cut body", complete(200, ok)[:80], "close", answered, ""},
		{"200 without a length", "HTTP/1.1 200\r\n" + jsonType + "\r\n" + ok, "close", " ", ""},
		{"200, line feeds only", strings.ReplaceAll(complete(200, ok), "\r", ""), "close", " ", ""},
		{"201", complete(201, ok), "close", refused, invalid},
		{"204", "HTTP/1.1 204 X\r\n\r\n", "hold", answered, invalid},
		{"not an object", complete(200, "[]"), "close", answered, invalid},
		{"null", complete(200, "null"), "close", answered, invalid},
		{"no JSON", complete(200, "{"), "close", answered, invalid},
		{"not UTF-8", complete(200, "{\"a\":\"\xff\"}"), "close", answered, invalid},

		{"redirect", "HTTP/1.1 302 X\r\nLocation: /y\r\nContent-Length: 9\r\n\r\n", "hold", redirect, ""},
		{"redirect with cut headers", "HTTP/1.1 302 X\r\nLoca", "close", redirect, ""},
		{"304", "HTTP/1.1 304 X\r\n\r\n", "close", redirect, ""},

		{"code of the service", complete(404, `{"error":{"code":"NOT_FOUND"}}`), "close", "NOT_FOUND NOT_FOUND", ""},
		{"code with another status", complete(403, `{"error":{"code":"NOT_FOUND"}}`), "close", refused, ""},
		{"code that is not known", complete(409, `{"error":{"code":"SYNTHETIC"}}`), "close", refused, ""},
		{"error that is not an object", complete(409, `{"error":1}`), "close", refused, ""},
		{"4xx of a proxy", "HTTP/1.1 403 X\r\nContent-Type: text/html\r\n\r\n<p>", "close", answered, ""},
		{"5xx", complete(503, `{"error":{"code":"DATABASE_UNAVAILABLE"}}`), "close", failed, ""},
		{"5xx of a proxy", "HTTP/1.1 502 X\r\nContent-Type: text/plain\r\n\r\nBad", "close", noAnswer, ""},
		{"600", complete(600, ok), "close", "SERVICE_UNAVAILABLE REQUEST_UNCERTAIN", ""},

		{"content type with parameters", strings.Replace(complete(200, ok), "json", "JSON ; charset=utf-8", 1), "close", " ", ""},
		{"other content type", strings.Replace(complete(200, ok), "json", "problem+json", 1), "close", answered, invalid},
		{"two content types", strings.Replace(complete(200, ok), jsonType, jsonType+jsonType, 1), "close", answered, invalid},
		{"the first length counts", strings.Replace(complete(200, ok), jsonType, jsonType+"Content-Length: 30\r\n", 1), "close", answered, ""},
		{"a line that is no header", strings.Replace(complete(200, ok), jsonType, "junk\r\n"+jsonType, 1), "close", answered, invalid},
		{"most headers", padding(maxHeaderLines), "close", " ", ""},
		{"too many headers", padding(maxHeaderLines + 1), "close", answered, ""},
		{"too many headers, 5xx", strings.Replace(padding(maxHeaderLines+1), "200", "503", 1), "close", answered, ""},
		{"header line too long", "HTTP/1.1 200 X\r\nX: " + strings.Repeat("y", maxReplyLine) + "\r\n\r\n", "close", answered, ""},

		{"chunks", chunked + "4\r\n{\"ok\r\n7;x=y\r\n\":true}\r\n0\r\nT: 1\r\n\r\n", "hold", " ", ""},
		{"cut chunk", chunked + "b\r\n{\"ok", "close", answered, ""},
		{"no last chunk", chunked + "b\r\n" + ok + "\r\n", "close", answered, ""},
		{"size that is not hex", chunked + "zz\r\n", "close", answered, ""},
		{"negative size", chunked + "-1\r\n", "close", answered, ""},

		{"largest body", large(200, maxReply), "close", " ", ""},
		{"body too large", large(200, maxReply+1), "close", answered, invalid},
		{"body too large, 5xx", large(503, maxReply+1), "close", noAnswer, ""},
		{"chunk too large", chunked + "7fffffffffffffff\r\n" + strings.Repeat("x", maxReply+1), "hold", answered, invalid},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := serve(t, c.reply, c.end)
			run := func(invalid codeError) string {
				one, two := get(), post()
				one.invalid, two.invalid = invalid, invalid
				_, first := s.client.request(t.Context(), one)
				_, second := s.client.request(t.Context(), two)
				return outcome(first) + " " + outcome(second)
			}
			if got := run(""); got != c.want {
				t.Errorf("got %q, want %q", got, c.want)
			}
			want := c.want
			if c.tolerant != "" {
				want = c.tolerant
			}
			if got := run("INVALID_RESPONSE"); got != want {
				t.Errorf("with a code for an invalid reply: got %q, want %q", got, want)
			}
			if got := len(s.seen()); got != 4 {
				t.Errorf("4 requests made %d connections", got)
			}
		})
	}
}

func TestRequestBytes(t *testing.T) {
	s := serve(t, complete(200, "{}"), "close")
	join := post()
	join.joinNames, join.keyDigest, join.idempotencyKey = true, strings.Repeat("ab", 32), "key-1"
	empty := post()
	empty.payload = map[string]any{}
	for _, q := range []call{get(), join, empty} {
		if _, err := s.client.request(t.Context(), q); err != nil {
			t.Fatal(err)
		}
	}
	const bearer = "Authorization: Bearer " + token + "\r\nAccept: application/json\r\n"
	want := []string{
		"GET /v1/x HTTP/1.1\r\nHost: chat.test\r\nAccept-Encoding: identity\r\n" + bearer + "\r\n",
		"POST /v1/x HTTP/1.1\r\nHost: chat.test\r\nAccept-Encoding: identity\r\nContent-Length: 7\r\n" +
			"Agent-Chat-Join-Names: 1\r\nAgent-Chat-Connection-Key-Digest: " + join.keyDigest + "\r\n" + bearer + jsonType +
			"Idempotency-Key: key-1\r\n\r\n{\"a\":1}",
		"POST /v1/x HTTP/1.1\r\nHost: chat.test\r\nAccept-Encoding: identity\r\nContent-Length: 2\r\n" + bearer + jsonType + "\r\n{}",
	}
	for i, got := range s.seen() {
		if got != want[i] {
			t.Errorf("request %d:\n%q, want\n%q", i, got, want[i])
		}
	}
}

// A number keeps every digit from the reply through the redactor to the parent.
func TestRequestNumbers(t *testing.T) {
	const body = `{"n":[9007199254740993,-9223372036854775809,1.10,1e400]}`
	result, err := serve(t, complete(200, body), "close").client.request(t.Context(), get())
	if err != nil {
		t.Fatal(err)
	}
	if got, err := json.Marshal(newRedactor(token).redact(result)); err != nil || string(got) != body {
		t.Errorf("got %s, %v, want %s", got, err, body)
	}
}

func TestRequestEnds(t *testing.T) {
	ended, cancel := context.WithCancel(t.Context())
	cancel()
	within := func(limit, submit time.Duration) func(*call) {
		return func(q *call) { q.deadline, q.submit = time.Now().Add(limit), submit }
	}
	for _, c := range []struct {
		name, reply string
		ctx         context.Context // nil: one that ends while the request waits
		change      func(*call)
		want        string
		sent        bool
	}{
		{"stop without a status", "HTTP/1.1 2", nil, func(*call) {}, "REQUEST_UNCERTAIN?", true},
		{"stop in the body", complete(200, "{}")[:70], nil, func(*call) {}, "REQUEST_UNCERTAIN", true},
		{"stop before the request", "", ended, func(*call) {}, "TRANSPORT_UNAVAILABLE?", false},
		{"deadline without a status", "", t.Context(), within(100*time.Millisecond, 0), "CLI_INTERRUPTED", true},
		{"deadline before the request", "", t.Context(), within(0, 0), "CLI_INTERRUPTED", false},
		{"too little time to send", "", t.Context(), within(time.Second, 2*time.Second), "CLI_INTERRUPTED", false},
		{"token of another form", "", t.Context(), func(q *call) { q.token += "\r\n" }, "UNAUTHENTICATED", false},
		{"line end in a header", "", t.Context(), func(q *call) { q.idempotencyKey = "a\r\nX: 1" }, "INVALID_REQUEST", false},
		{"payload that is not JSON", "", t.Context(), func(q *call) { q.payload["a"] = "\xff" }, "INVALID_REQUEST", false},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := serve(t, c.reply, "hold")
			ctx := c.ctx
			if ctx == nil {
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(t.Context(), 100*time.Millisecond)
				defer cancel()
			}
			q := post()
			c.change(&q)
			start := time.Now()
			_, err := s.client.request(ctx, q)
			if took := time.Since(start); outcome(err) != c.want || took >= stepTime {
				t.Errorf("got %q after %v, want %q at once", outcome(err), took, c.want)
			}
			if sent := strings.Join(s.seen(), "") != ""; sent != c.sent {
				t.Errorf("sent: %v, want %v", sent, c.sent)
			}
		})
	}
}

// Each read has its own limit, and the deadline ends them all.
func TestReadLimits(t *testing.T) {
	for _, c := range []struct {
		name            string
		pause, deadline time.Duration
		fails           bool
		after           time.Duration
	}{
		{"slow", stepTime - time.Millisecond, 0, false, 4 * (stepTime - time.Millisecond)},
		{"silent", stepTime + time.Millisecond, 0, true, stepTime},
		{"slow with a deadline", stepTime - time.Millisecond, 2 * stepTime, true, 2 * stepTime},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				server, conn := net.Pipe()
				var peer sync.WaitGroup
				peer.Go(func() {
					defer server.Close()
					for part := range strings.SplitSeq("HTTP/1.1 200 X\r\n|"+jsonType+"|Content-Length: 2\r\n\r\n|{}", "|") {
						time.Sleep(c.pause)
						if _, err := io.WriteString(server, part); err != nil {
							return
						}
					}
				})
				defer peer.Wait()
				defer conn.Close()
				var q call
				start := time.Now()
				if c.deadline != 0 {
					q.deadline = start.Add(c.deadline)
				}
				var r reply
				err := r.read(bufio.NewReader(stepReader{conn, q}))
				if took := time.Since(start); (err != nil) != c.fails || took != c.after {
					t.Errorf("got %v after %v, want a failure: %v, after %v", err, took, c.fails, c.after)
				}
			})
		})
	}
}

func TestRequestTLS(t *testing.T) {
	var requests atomic.Int32
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		requests.Add(1)
		conn, _, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		io.WriteString(conn, "HTTP/1.1 200 X\r\n"+jsonType+"\r\n{}")
		// The connection ends inside the next record, and without the close message of TLS.
		raw := conn.(interface{ NetConn() net.Conn }).NetConn()
		io.WriteString(raw, "\x17\x03\x03\x00\x20x")
		raw.Close()
	}))
	server.StartTLS()
	defer server.Close()
	roots := server.Client().Transport.(*http.Transport).TLSClientConfig.RootCAs
	address := server.Listener.Addr().(*net.TCPAddr).AddrPort()
	refusing := netip.MustParseAddrPort("255.255.255.255:1") // TCP has no broadcast, so this fails at once
	name := &client{secure: true, host: "example.com", authority: "example.com", roots: roots}
	other := &client{secure: true, host: "chat.test", authority: "chat.test", roots: roots}
	unknown := &client{secure: true, host: "example.com", authority: "example.com"}
	literal := &client{secure: true, host: "127.0.0.1", authority: "127.0.0.1", roots: roots}
	for _, c := range []struct {
		name      string
		client    *client
		addresses []netip.AddrPort
		want      string
		requests  int32
	}{
		{"name", name, []netip.AddrPort{address}, "", 1},
		{"address", literal, []netip.AddrPort{address}, "", 1},
		{"second address", name, []netip.AddrPort{refusing, address}, "", 1},
		{"no address accepts", name, []netip.AddrPort{refusing}, "TRANSPORT_UNAVAILABLE?", 0},
		{"another name, and no second address", other, []netip.AddrPort{address, address}, "TRANSPORT_UNAVAILABLE?", 0},
		{"unknown authority", unknown, []netip.AddrPort{address}, "TRANSPORT_UNAVAILABLE?", 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			requests.Store(0)
			c.client.addresses = c.addresses
			if _, err := c.client.request(t.Context(), post()); outcome(err) != c.want || requests.Load() != c.requests {
				t.Errorf("got %q and %d requests, want %q and %d", outcome(err), requests.Load(), c.want, c.requests)
			}
		})
	}
}

func TestResolveOrigin(t *testing.T) {
	ended, cancel := context.WithCancel(t.Context())
	cancel()
	for _, c := range []struct {
		origin, authority, address, want string
		ctx                              context.Context
	}{
		{"https://127.0.0.1", "127.0.0.1", "127.0.0.1:443", "", t.Context()},
		{"http://127.0.0.1:8080", "127.0.0.1:8080", "127.0.0.1:8080", "", t.Context()},
		{"http://[::1]", "[::1]", "[::1]:80", "", t.Context()},
		{"https://127.0.0.1:443", "", "", "INVALID_ORIGIN", t.Context()},
		{"http://chat.test", "", "", "INVALID_ORIGIN", t.Context()},
		{"https://chat.test", "", "", "TRANSPORT_UNAVAILABLE", ended},
	} {
		got, err := resolveOrigin(c.ctx, c.origin)
		if outcome(err) != c.want {
			t.Errorf("%s: got %q, want %q", c.origin, outcome(err), c.want)
		}
		if err == nil && (got.authority != c.authority || len(got.addresses) != 1 || got.addresses[0].String() != c.address) {
			t.Errorf("%s: got %q at %v, want %q at %s", c.origin, got.authority, got.addresses, c.authority, c.address)
		}
	}
}

func FuzzReply(f *testing.F) {
	for _, seed := range []string{
		complete(200, "{}"), complete(503, `{"error":{"code":"X"}}`)[:70], "HTTP/1.1 302 X\r\nLocation: /\r\n\r\n",
		"HTTP/1.1 100 X\r\n\r\nHTTP/1.1 200 OK\r\n" + jsonType + "Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
	} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, raw string) {
		var r reply
		err := r.read(bufio.NewReaderSize(strings.NewReader(raw), maxReplyLine))
		if r.status != 0 && (r.status <= 100 || r.status > 999) {
			t.Fatalf("status %d", r.status)
		}
		if r.status == 0 && err == nil || len(r.body) > len(raw) {
			t.Fatalf("status %d, %d bytes of body and %v", r.status, len(r.body), err)
		}
		// Nothing after a whole status line may turn an answer into no answer. 100 is not the answer yet.
		line, _, whole := strings.Cut(raw, "\n")
		if whole && !strings.Contains(line, "100") && r.status == 0 && !errors.Is(err, errRejected) {
			t.Fatalf("no answer in %q", raw)
		}
		if err != nil {
			return
		}
		if object, err := r.decode(); err == nil {
			if _, err := json.Marshal(object); object == nil || err != nil {
				t.Fatalf("decoded %v, which gives %v", object, err)
			}
		}
	})
}

func TestClientParity(t *testing.T) {
	contract, source, protocol := readPython(t, "contract.py"), readPython(t, "client.py"), readPython(t, "protocol.py")
	table := matchOne(t, contract, `(?s)\nHTTP_ERROR_STATUS = \{(.+?)\n\}`)
	want := map[string]int{}
	for _, row := range regexp.MustCompile(`(?m)^    "([A-Z_]+)": (\d+),$`).FindAllStringSubmatch(table, -1) {
		status, err := strconv.Atoi(row[2])
		if err != nil {
			t.Fatal(err)
		}
		want[row[1]] = status
	}
	if !maps.Equal(errorStatus, want) {
		t.Errorf("error status: Go has %v, Python has %v", errorStatus, want)
	}
	for _, c := range []struct{ name, got, want string }{
		{"step", strconv.FormatInt(stepTime.Milliseconds(), 10), matchOne(t, contract, `(?m)^LOCK_TIMEOUT_MS = (\d+)$`)},
		{"step in seconds", "LOCK_TIMEOUT_MS / 1000", matchOne(t, contract, `(?m)^CLIENT_STEP_SECONDS = (.+)$`)},
		{"reply", strconv.Itoa(maxReply >> 20), matchOne(t, source, `self\._remaining = (\d+) \* 1024 \* 1024\n`)},
		{"names header", "Agent-Chat-Join-Names", matchOne(t, protocol, `(?m)^JOIN_NAMES_HEADER = "(.+)"$`)},
		{"digest header", "Agent-Chat-Connection-Key-Digest", matchOne(t, protocol, `(?m)^CONNECTION_KEY_DIGEST_HEADER = "(.+)"$`)},
	} {
		if c.got != c.want {
			t.Errorf("%s: Go has %s, Python has %s", c.name, c.got, c.want)
		}
	}
}

// A line end can come later than the chunk before it.
func TestChunksThatComeByteByByte(t *testing.T) {
	from := bufio.NewReader(iotest.OneByteReader(strings.NewReader("4\r\n{\"ok\r\n7\r\n\":true}\r\n0\r\n\r\nnext")))
	var body strings.Builder
	err := readChunks(from, func(size int64) error {
		_, err := io.CopyN(&body, from, size)
		return err
	})
	if err != nil || body.String() != `{"ok":true}` {
		t.Errorf("body %q, %v", body.String(), err)
	}
	if rest, _ := io.ReadAll(from); string(rest) != "next" {
		t.Errorf("rest %q", rest)
	}
}

func TestHostHeader(t *testing.T) {
	for origin, want := range map[string]string{
		"https://127.0.0.1": "127.0.0.1", "https://127.0.0.1:08443": "127.0.0.1:8443",
		"http://127.0.0.1": "127.0.0.1", "http://127.0.0.1:443": "127.0.0.1:443", "https://[::1]:8443": "[::1]:8443", "https://[::1]": "[::1]",
	} {
		c, err := resolveOrigin(t.Context(), origin)
		if err != nil {
			t.Errorf("%s: %v", origin, err)
			continue
		}
		equal(t, origin, c.authority, want)
	}
}
