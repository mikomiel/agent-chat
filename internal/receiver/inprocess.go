package receiver

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"slices"

	"github.com/mikomiel/sessionyard/internal/local"
	core "github.com/mikomiel/sessionyard/internal/worker"
)

// safeCodes (worker-core.js, SAFE_CODES) are the codes of the core that may reach a notice.
var safeCodes = []string{
	"UNAUTHENTICATED", "SESSION_FORBIDDEN", "CSRF_FORBIDDEN", "ROOM_FORBIDDEN", "STATE_KEY_FORBIDDEN",
	"BINDING_CONFLICT", "ROOM_CONFLICT", "ROLE_CONFLICT", "STALE_INSTANCE", "IDEMPOTENCY_CONFLICT",
	"NOT_FOUND", "MESSAGE_EXPIRED", "CURSOR_EXPIRED", "INVALID_REQUEST", "INVALID_RESPONSE",
	"INVALID_RECIPIENT", "INVALID_CURSOR", "INVALID_ORIGIN", "DELIVERY_DISABLED", "DELIVERY_BLOCKED",
	"DELIVERY_INELIGIBLE", "DELIVERY_IN_FLIGHT", "DELIVERY_BATCH_CONFLICT", "DELIVERY_CLOSED",
	"DELIVERY_EXHAUSTED", "DELIVERY_BACKOFF", "CONSULTATION_LIMIT", "WAKE_LIMIT", "INSTANCE_LIMIT",
	"REGISTRATION_LIMIT", "PUBLICATION_LIMIT", "BINDING_FILE_UNSAFE", "BINDING_FILE_INVALID",
	"BINDING_FILE_CONFLICT", "REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE",
	"REDIRECT_REFUSED", "HTTP_REFUSED", "CONFIG_FILE_UNSAFE",
}

// inProcess is the worker in this process.
type inProcess struct{ instance *core.Instance }

func (w inProcess) join() (joinedSession, error) {
	answer, err := w.instance.Join()
	if err != nil {
		return joinedSession{}, workerFailure("join", err)
	}
	var joined joinedSession
	if json.Unmarshal(answer, &joined, local.LikeNode) != nil {
		return joinedSession{}, &workerError{operation: "join", code: "CHAT_PROTOCOL_INVALID"}
	}
	return joined, nil
}

func (w inProcess) request(operation string, fields any) (jsontext.Value, error) {
	answer, err := w.instance.Request(operation, fields)
	if err != nil {
		return nil, workerFailure(operation, err)
	}
	return answer, nil
}

func (w inProcess) receipts(ctx context.Context, operation string, fields any) (jsontext.Value, error) {
	answer, err := w.instance.Receipts(ctx, operation, fields)
	if err != nil {
		return nil, workerFailure(operation, err)
	}
	return answer, nil
}

func (w inProcess) stop() { w.instance.Stop() }

func (w inProcess) closed() <-chan struct{} { return w.instance.Closed() }

func workerFailure(operation string, err error) error {
	refusal, ok := errors.AsType[core.Refusal](err)
	if !ok {
		return &workerError{operation: operation, code: err.Error()} // one of the fixed codes of core.Instance
	}
	failure := &workerError{operation: operation, code: "CHAT_WORKER_REFUSED"}
	if slices.Contains(safeCodes, refusal.Error()) {
		failure.workerCode = refusal.Error()
	}
	return failure
}
