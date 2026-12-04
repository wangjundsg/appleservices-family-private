package dashboard

import (
	"context"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestHandoffConcurrentCallbackQueuesBeforeReceipt(t *testing.T) {
	s := registerTestServer(t)
	folder := registerFixture(t, s, pipelineReceipt{Stage: "terms", Status: "needs_review", AccountCreated: true})
	if err := writeRegisterJSON(filepath.Join(folder, "input.json"), handoffInput{Email: "fixture@example.test", Handoff: "dashboard"}); err != nil {
		t.Fatal(err)
	}
	s.handoffMu.Lock()
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		done <- registerTestCall(s, "POST", "/api/register/"+testRegisterID+"/handoff", `{"action":"activate-saved"}`)
	}()
	select {
	case <-done:
		s.handoffMu.Unlock()
		t.Fatal("parallel callback was rejected instead of queued")
	case <-time.After(20 * time.Millisecond):
	}
	s.handoffMu.Unlock()
	select {
	case response := <-done:
		if !strings.Contains(response.Body.String(), "activation-fresh-login-required") {
			t.Fatal("queued callback did not reach original policy")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("queue did not drain")
	}
}

func TestHandoffCancelledQueueDoesNotWriteIntent(t *testing.T) {
	s := registerTestServer(t)
	folder := registerFixture(t, s, pipelineReceipt{Stage: "terms", Status: "needs_review", AccountCreated: true})
	writeRegisterJSON(filepath.Join(folder, "input.json"), handoffInput{Email: "fixture@example.test", Handoff: "dashboard"})
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	r := httptest.NewRequest("POST", "/api/register/"+testRegisterID+"/handoff", strings.NewReader(`{"action":"activate-saved"}`)).WithContext(ctx)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	s.serveRegistrationHandoff(w, r, testRegisterID)
	var receipts map[string]handoffReceipt
	if readRegisterJSON(filepath.Join(folder, "handoff-actions.json"), &receipts) == nil {
		t.Fatal("cancelled callback wrote an operation")
	}
	if !strings.Contains(w.Body.String(), "handoff_queue_timeout") {
		t.Fatal("queue cancellation unclassified")
	}
}
