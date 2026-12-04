package dashboard

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestQueueForwardingReturnsStableTaskWithoutAppleMutation(t *testing.T) {
	s, account := productionFixture(t)
	reads := 0
	source := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/api/forwarding/domains" {
			t.Error("queue attempted a remote mutation")
			w.WriteHeader(400)
			return
		}
		reads++
		json.NewEncoder(w).Encode(map[string]any{"items": []string{"first.test", "second.test"}})
	}))
	defer source.Close()
	clients := map[string]any{}
	for _, name := range []string{"domain", "outlook", "receipt"} {
		clients[name] = map[string]string{"url": source.URL, "key": "fixture"}
	}
	if err := os.MkdirAll(filepath.Join(s.workbenchRoot(), "assets", "config"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := writeRegisterJSON(filepath.Join(s.workbenchRoot(), "assets", "config", "forwarding-clients.json"), clients); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	first, err := s.QueueForwarding(ctx, account.ID, "failed-binding-operation-001", "previous-operation", "old@example.test")
	if err != nil || first == "" {
		t.Fatalf("queue failed: %v", err)
	}
	again, err := s.QueueForwarding(ctx, account.ID, "failed-binding-operation-001", "previous-operation", "old@example.test")
	if err != nil || again != first || reads != 1 {
		t.Fatalf("queue replay was not stable: %v reads=%d", err, reads)
	}
	var tasks []struct {
		Tasks []struct {
			ID    string `json:"id"`
			State string `json:"state"`
		} `json:"tasks"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "batches"}, &tasks); err != nil || len(tasks) != 1 || len(tasks[0].Tasks) != 1 || tasks[0].Tasks[0].ID != first || tasks[0].Tasks[0].State != "queued" {
		t.Fatalf("incorrect queued receipt: %v", err)
	}
	if _, err := s.QueueForwarding(ctx, "missing", "failed-binding-operation-001", "previous-operation", "old@example.test"); err == nil {
		t.Fatal("unknown workspace accepted")
	}
}
