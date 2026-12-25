package receiver

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// One in-process worker against a server that echoes a credential and holds the receipts and status requests.
func TestInProcessWorker(t *testing.T) {
	const id, boot = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
	token := strings.Repeat("ab", 32)
	ended := make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reply := object{"instance_id": id, "session_id": id}
		switch r.URL.Path {
		case "/v1/sessions":
			reply["room_id"], reply["host"], reply["harness"] = id, token, "claude"
		case "/v1/instance/receipts/feed", "/v1/instance/status":
			<-r.Context().Done()
			return
		case "/v1/instance/end":
			ended <- struct{}{}
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(reply)
	}))
	defer server.Close()
	directory := t.TempDir()
	os.Chmod(directory, 0o700)
	w, _ := InProcess(nil)
	joined, err := w.Do(t.Context(), object{"op": "join", "enabled": true, "directory": directory, "server_origin": server.URL,
		"host_token": token, "native_session_id": "s", "boot_id": boot, "harness": "claude"})
	if err != nil {
		t.Fatal(err)
	}
	if host := joined.(object)["host"]; host != "[REDACTED]" {
		t.Fatalf("the join answer has host %v", host)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 100*time.Millisecond)
	defer cancel()
	if answer, err := w.Do(ctx, object{"op": "receipts"}); err != nil || answer.(object)["refused"] != "CLI_INTERRUPTED" {
		t.Fatalf("a cancelled receipts request gave %v, %v", answer, err)
	}
	failed := make(chan error, 1)
	go func() { _, err := w.Do(t.Context(), object{"op": "status"}); failed <- err }()
	time.Sleep(100 * time.Millisecond)
	began := time.Now()
	closed := make(chan error, 1)
	go func() { closed <- w.Close(t.Context()) }()
	var known *WorkerError
	if err := <-failed; !errors.As(err, &known) || known.Code != "CHAT_REQUEST_UNCERTAIN" || time.Since(began) > time.Second {
		t.Fatalf("close left the running request with %v", err)
	}
	if err := <-closed; err != nil || time.Since(began) > 5*time.Second {
		t.Fatalf("close took %v and gave %v", time.Since(began), err)
	}
	<-ended
	if _, err := os.Stat(filepath.Join(directory, boot+".json")); !os.IsNotExist(err) {
		t.Fatal("the instance file is still there")
	}
}
