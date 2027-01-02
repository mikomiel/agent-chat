package receiver

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"slices"
	"strings"

	"github.com/mikomiel/sessionyard/internal/local"
)

// This file is what the receiver needs from integrations/shared/worker-core.js.

// joinRequest is what a worker needs to join. It holds the host token: never print it.
type joinRequest struct {
	directory, serverOrigin, hostToken string
	sessionID                          string // of the harness
	bootID                             string
	keyDigest                          string              // of the connection key, or "" without one
	cwd                                string              // workspace of the harness, or "" without one
	repositories                       map[string][]string // detected from cwd's origin remote, if any
}

// worker owns one instance on the server: its join, its requests and its end. The receiver calls join once and first, and
// then sends one request at a time.
//
// Each call returns at the worker's own time limit at the latest, and at once when the worker stops or ends by itself. An
// error is a *workerError. It proves nothing about the lease; its code does.
type worker interface {
	join() (joinedSession, error)
	// request returns the answer, a JSON object. An answer with a "refused" code is no error: the worker serves on.
	request(operation string, fields any) (jsontext.Value, error)
	// receipts is request for the two operations that a cancel can end: "receipts", without fields, and "receipts_delivered".
	// The receiver calls it only when the join named receiptsCancel. It is one request at a time with request.
	//
	// The end of ctx stands for SIGUSR1 and its repeat in worker-core.js. ctx belongs to this call and has no deadline, and the
	// receiver can cancel it at any moment:
	//   - before the call, or before the request is sent: nothing is sent.
	//   - while the request runs: the call does not wait for the server any more.
	//   - after the answer is read: nothing happens, now or to a later request. The call can then return that answer.
	// A cancelled call returns at once, with {"refused":"CLI_INTERRUPTED"} and no error, and the worker serves on. The server
	// can still have applied it. An error is a failure of the worker, as for request.
	receipts(ctx context.Context, operation string, fields any) (jsontext.Value, error)
	// stop ends the instance. It does not wait and can be called again.
	stop()
	// closed is closed when the worker has ended, and nothing of it runs any more.
	closed() <-chan struct{}
}

// receiptsCancel is the capability of a worker that ends a receipts request on a cancel (worker-core.js:18-30).
const receiptsCancel = "receipts-cancel"

// workerError is a failure that ended the worker. Its text reaches the user, so code and workerCode are only fixed names,
// never output of the worker or of the server.
type workerError struct {
	operation  string
	code       string
	workerCode string // the code of the core, when it gave one
}

// Error is describeFailure (worker-core.js:67-71).
func (e *workerError) Error() string {
	parts := []string{e.operation, e.code, e.workerCode}
	return strings.Join(slices.DeleteFunc(parts, func(part string) bool { return part == "" }), ":")
}

// describeFailure (worker-core.js:67-71) is the reason that the user reads when chat stops.
func describeFailure(err error) string {
	if failure, ok := errors.AsType[*workerError](err); ok {
		return failure.Error()
	}
	return errLifecycleFailed.Error()
}

// refusedCode (receiver.js:74) is the code of an answer that refuses, or "".
func refusedCode(answer jsontext.Value) string {
	var fields struct {
		Refused any `json:"refused"`
	}
	if json.Unmarshal(answer, &fields, local.LikeNode) != nil {
		return ""
	}
	code, _ := fields.Refused.(string)
	return code
}
