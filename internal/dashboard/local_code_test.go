package dashboard

import (
	"context"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	appleservices "github.com/Laky-64/appleservices"
	"github.com/Laky-64/appleservices/nativeadi"
	"howett.net/plist"
)

func stoppedCodeFixture(t *testing.T) (*Server, *Account) {
	t.Helper()
	dir := t.TempDir()
	a := &Account{ID: "fixture", AppleID: "owner@example.test", Dir: dir}
	s, err := New(Config{Dir: dir, Port: 0})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.listener.Close() })
	s.accounts = []*Account{a}
	saved := appleservices.Session{AppleID: a.AppleID, DSID: "fixture-dsid"}
	accepted := acceptedICloudCheckpoint{Session: appleservices.Session{AppleID: a.AppleID, DSID: "icloud-fixture", Tokens: map[string]string{"mmeAuthToken": "fixture"}}, ADSID: saved.DSID, ServiceData: map[string]any{}}
	for name, value := range map[string]any{
		"session.json": saved, "icloud-accepted.json": accepted,
		"device.json":  appleservices.Device{Identifier: make([]byte, 16), SerialNumber: "FIXTURE"},
		"runtime.json": map[string]any{"running": false, "renewal_http_status": 401},
	} {
		data, _ := json.Marshal(value)
		if err := os.WriteFile(filepath.Join(dir, name), data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	profile := filepath.Join(dir, "native-adi")
	if err := os.MkdirAll(filepath.Join(profile, "anisette_test"), 0700); err != nil {
		t.Fatal(err)
	}
	data, _ := plist.Marshal(map[string]any{"push": map[string]any{"token": make([]byte, 32)}}, plist.XMLFormat)
	if err := os.WriteFile(filepath.Join(profile, "hw_info.plist"), data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(profile, "anisette_test", "state.plist"), []byte("existing-fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	return s, a
}

func TestStoppedAccountCodeUsesBoundIdentityWithoutChangingHealth(t *testing.T) {
	s, a := stoppedCodeFixture(t)
	before, _ := os.ReadFile(filepath.Join(a.Dir, "runtime.json"))
	r := s.stoppedAccountCode(context.Background(), a, func(ctx context.Context, cfg nativeadi.Config) (string, error) {
		if cfg.ProfileDir != filepath.Join(a.Dir, "native-adi") || cfg.Serial != "FIXTURE" || len(cfg.PushToken) != 32 {
			t.Fatal("wrong identity")
		}
		if _, ok := ctx.Deadline(); !ok {
			t.Fatal("unbounded generation")
		}
		return "123456", nil
	})
	if !r.OK || r.Code != "123456" || r.HideAt.IsZero() {
		t.Fatal("stopped account could not generate")
	}
	after, _ := os.ReadFile(filepath.Join(a.Dir, "runtime.json"))
	if string(before) != string(after) {
		t.Fatal("code generation changed health")
	}
	for _, name := range []string{"session.json", "icloud-accepted.json", "runtime.json"} {
		data, _ := os.ReadFile(filepath.Join(a.Dir, name))
		if strings.Contains(string(data), "123456") {
			t.Fatal("code persisted")
		}
	}
}

func TestStoppedAccountCodeGuards(t *testing.T) {
	for _, kind := range []string{"protected", "wrong-account", "missing-profile", "busy", "canceled"} {
		t.Run(kind, func(t *testing.T) {
			s, a := stoppedCodeFixture(t)
			ctx := context.Background()
			switch kind {
			case "protected":
				os.WriteFile(filepath.Join(a.Dir, "account-guard.json"), []byte(`{"version":1,"blocked":true}`), 0600)
			case "wrong-account":
				a.AppleID = "other@example.test"
			case "missing-profile":
				os.Remove(filepath.Join(a.Dir, "native-adi", "anisette_test", "state.plist"))
			case "busy":
				s.launchMu.Lock()
				defer s.launchMu.Unlock()
			case "canceled":
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
			}
			r := s.stoppedAccountCode(ctx, a, func(context.Context, nativeadi.Config) (string, error) { t.Fatal("guard bypassed"); return "", nil })
			if r.OK || r.Code != "" {
				t.Fatal("guard returned code")
			}
		})
	}
}

func TestStoppedAccountCodeFailureIsPrivate(t *testing.T) {
	s, a := stoppedCodeFixture(t)
	for _, bad := range []bool{true, false} {
		r := s.stoppedAccountCode(context.Background(), a, func(context.Context, nativeadi.Config) (string, error) {
			if bad {
				return "123456", errors.New("private 123456")
			}
			return "invalid", nil
		})
		if r.OK || r.Code != "" || r.Stage != "code_generation_failed" || strings.Contains(r.Message, "123456") {
			t.Fatal("invalid code or private failure exposed")
		}
	}
	r := s.stoppedAccountCode(context.Background(), a, func(context.Context, nativeadi.Config) (string, error) {
		os.WriteFile(filepath.Join(a.Dir, "account-guard.json"), []byte(`{"version":1,"blocked":true}`), 0600)
		return "123456", nil
	})
	if r.OK || r.Code != "" || r.Stage != "account_protected" {
		t.Fatal("protection during generation ignored")
	}
}

func TestStoppedAccountCodeHTTPRoutesToLocalIdentity(t *testing.T) {
	s, a := stoppedCodeFixture(t)
	view := s.snapshot(context.Background())
	if !view.CodeReady || view.Status.Running || view.ControlReady || view.Status.SessionVerified {
		t.Fatal("local code readiness still depends on running device session")
	}
	os.Remove(filepath.Join(a.Dir, "native-adi", "anisette_test", "state.plist"))
	if s.snapshot(context.Background()).CodeReady {
		t.Fatal("missing identity advertised ready")
	}
	r := httptest.NewRequest("POST", s.URL()+"/api/action?account="+a.ID, strings.NewReader(`{"action":"code"}`))
	r.Header.Set("X-App-Token", s.token)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	s.ServeHTTP(w, r)
	if !strings.Contains(w.Body.String(), "code_identity_unavailable") {
		t.Fatal("stopped account still requires running worker")
	}
}
