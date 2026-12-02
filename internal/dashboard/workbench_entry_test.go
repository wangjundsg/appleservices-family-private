package dashboard

import (
	"net/http/httptest"
	"strings"
	"testing"
)

func TestWorkbenchLocalCreationCannotBypassQueue(t *testing.T) {
	s := workbenchTestServer(t)
	w := httptest.NewRecorder()
	r := httptest.NewRequest("POST", "/api/register", strings.NewReader(`{"browserMode":"local"}`))
	r.Header.Set("Content-Type", "application/json")
	s.serveRegistration(w, r)
	if w.Code != 409 || !strings.Contains(w.Body.String(), "workbench_creation_required") {
		t.Fatalf("local legacy entry: %d %s", w.Code, w.Body.String())
	}
	if rows := workbenchRequest(t, s, "GET", "batches", ""); strings.TrimSpace(rows.Body.String()) != "[]" {
		t.Fatal("rejected legacy request created a batch")
	}
}
