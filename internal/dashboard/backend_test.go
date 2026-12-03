package dashboard

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/Laky-64/appleservices/internal/control"
)

func backendFixture(t *testing.T) *Server {
	t.Helper()
	s, err := NewBackend(Config{Dir: t.TempDir(), ManualStart: true}, "http://127.0.0.1:8788/internal/apple")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := s.CloseBackend(context.Background()); err != nil {
			t.Error(err)
		}
	})
	return s
}

func TestBackendNoListenerOwnerAndPrivateRoutes(t *testing.T) {
	s := backendFixture(t)
	if s.listener != nil {
		t.Fatal("embedded engine opened a port")
	}
	if _, err := NewBackend(s.config, s.URL()); err == nil {
		t.Fatal("second owner accepted")
	}
	for _, path := range []string{"/", "/workbench", "/api/mail-bridge/credentials", "/api/register/reg-20261204-1234567890abcdef/handoff"} {
		w := httptest.NewRecorder()
		s.BackendHandler().ServeHTTP(w, httptest.NewRequest("POST", path, nil))
		if w.Code != 404 {
			t.Fatalf("private surface exposed: %s", path)
		}
	}
	w := httptest.NewRecorder()
	s.BackendHandler().ServeHTTP(w, httptest.NewRequest("GET", "/api/unknown", nil))
	if w.Code != 404 {
		t.Fatal("API routing unavailable")
	}
	for _, target := range []string{"/api/view", "/api/register/reg-20261204-1234567890abcdef/handoff"} {
		w = httptest.NewRecorder()
		r := httptest.NewRequest("POST", "http://127.0.0.1:8788"+target, nil)
		s.CallbackHandler().ServeHTTP(w, r)
		if w.Code != 403 {
			t.Fatal("callback accepted without private token")
		}
	}
}

func TestBackendCloseDrainsChildrenAndRetainsOwnerOnTimeout(t *testing.T) {
	s := backendFixture(t)
	finish := make(chan struct{})
	s.trackRunner(func() { <-finish })
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	if err := s.CloseBackend(ctx); err == nil {
		t.Fatal("live child was abandoned")
	}
	if _, err := NewBackend(s.config, s.URL()); err == nil {
		t.Fatal("owner released before child drained")
	}
	w := httptest.NewRecorder()
	s.BackendHandler().ServeHTTP(w, httptest.NewRequest("GET", "/api/view", nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Fatal("new work admitted while draining")
	}
	if !s.beginBackendRequest(true) {
		t.Fatal("child callback closed before draining")
	}
	s.backend.callbacks.Done()
	close(finish)
	if err := s.CloseBackend(context.Background()); err != nil {
		t.Fatal(err)
	}
	if s.beginBackendRequest(true) {
		s.backend.callbacks.Done()
		t.Fatal("callback still accepted after shutdown")
	}
	next, err := NewBackend(s.config, s.URL())
	if err != nil {
		t.Fatal(err)
	}
	_ = next.CloseBackend(context.Background())
}

func TestBackendRunCancellationAndDoubleStart(t *testing.T) {
	s := backendFixture(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := s.RunBackend(ctx); err != nil {
		t.Fatal(err)
	}
	if err := s.RunBackend(ctx); err == nil {
		t.Fatal("lifecycle started twice")
	}
}

func TestBackendReadbackRejectsMissingIdentityBeforeApple(t *testing.T) {
	s := backendFixture(t)
	for _, pair := range [][2]string{{"", "task"}, {"workspace", ""}, {"missing", "task"}} {
		if _, err := s.ReadForwarding(context.Background(), pair[0], pair[1]); err == nil {
			t.Fatal("unbound identity accepted")
		}
	}
}

func TestBackendDeviceBridgeRejectsIdentityAndUnapprovedPassword(t *testing.T) {
	s := backendFixture(t)
	s.accounts = []*Account{{ID: "fixture", AppleID: "fixture@example.test", Dir: s.config.Dir}}
	for _, identity := range [][2]string{{"", "fixture@example.test"}, {"fixture", "other@example.test"}} {
		if value, err := s.DevicePassword(context.Background(), identity[0], identity[1]); err == nil || value != "" {
			t.Fatal("password identity mismatch accepted")
		}
		if value, err := s.DeviceCode(context.Background(), identity[0], identity[1]); err == nil || value != "" {
			t.Fatal("OTP identity mismatch accepted")
		}
	}
	if value, err := s.DevicePassword(context.Background(), "fixture", "fixture@example.test"); err == nil || value != "" {
		t.Fatal("password exported without explicit handoff")
	}
}

func TestBackendDeviceCodeUsesExistingWorkerWithoutMailOTP(t *testing.T) {
	s := backendFixture(t)
	s.config.Worker, _ = os.Executable()
	a := &Account{ID: "fixture", AppleID: "fixture@example.test", Dir: s.config.Dir}
	s.accounts = []*Account{a}
	calls := 0
	worker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/view":
			json.NewEncoder(w).Encode(control.View{CodeReady: true, Capabilities: []string{control.LocalCodeCapability}})
		case "/action":
			var action control.Action
			_ = json.NewDecoder(r.Body).Decode(&action)
			if action.Action != "code" {
				t.Error("device bridge performed non-code action")
			}
			calls++
			json.NewEncoder(w).Encode(control.Result{OK: true, Code: "001234", CodeKind: "local"})
		default:
			http.NotFound(w, r)
		}
	}))
	defer worker.Close()
	if err := writeRegisterJSON(s.config.Dir+"/runtime.json", Status{PID: os.Getpid(), Running: true}); err != nil {
		t.Fatal(err)
	}
	if err := writeRegisterJSON(s.config.Dir+"/control.json", control.Record{PID: os.Getpid(), URL: worker.URL, Token: strings.Repeat("ab", 32)}); err != nil {
		t.Fatal(err)
	}
	code, err := s.DeviceCode(context.Background(), a.ID, a.AppleID)
	if err != nil || code != "001234" || calls != 1 {
		t.Fatal("existing local code provider not used", err)
	}
	if !s.forwardingWorkerIdle(a) {
		t.Fatal("online device blocked forwarding")
	}
}

func TestBackendCallbackMountRoutesPrivateHandoff(t *testing.T) {
	s := backendFixture(t)
	r := httptest.NewRequest("POST", "http://127.0.0.1:8788/internal/apple/api/register/reg-20261204-1234567890abcdef/handoff", strings.NewReader(`{}`))
	r.Header.Set("X-App-Token", s.token)
	w := httptest.NewRecorder()
	http.StripPrefix("/internal/apple", s.CallbackHandler()).ServeHTTP(w, r)
	if w.Code == http.StatusForbidden || w.Code == http.StatusServiceUnavailable || strings.Contains(w.Body.String(), s.token) {
		t.Fatal("private callback did not reach original handoff safely")
	}
}
