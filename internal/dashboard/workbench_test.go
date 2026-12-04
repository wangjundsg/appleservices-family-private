package dashboard

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func workbenchTestServer(t *testing.T) *Server {
	t.Helper()
	python, err := exec.LookPath("python")
	if err != nil {
		t.Skip("Python unavailable")
	}
	repo, err := filepath.Abs(filepath.Join("..", ".."))
	if err != nil {
		t.Fatal(err)
	}
	s, err := New(Config{Dir: t.TempDir(), RepoRoot: repo, Python: python, ManualStart: true})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.listener.Close() })
	for _, key := range []string{"SMS_API_KEY_HERO", "HERO_API_KEY", "YESCAPTCHA_API_KEY", "YESCAPTCHA_KEY"} {
		t.Setenv(key, "")
	}
	t.Setenv("YESCAPTCHA_KEY", "synthetic-captcha-key")
	credential := filepath.Join(s.config.Dir, "fixture.dpapi")
	if err := os.WriteFile(credential, []byte("synthetic credential"), 0600); err != nil {
		t.Fatal(err)
	}
	config := filepath.Join(s.config.Dir, "fixture-registration.json")
	t.Setenv("APPLESERVICES_REGISTER_CONFIG", config)
	if err := writeRegisterJSON(config, map[string]any{"resources": map[string]string{"credentialFile": credential}}); err != nil {
		t.Fatal(err)
	}
	return s
}

func TestWorkbenchMigratesRegistryAfterBackupAndIgnoresLegacyWrites(t *testing.T) {
	s := workbenchTestServer(t)
	dir := filepath.Join(s.config.Dir, "accounts", "fixture")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := writeRegisterJSON(filepath.Join(dir, "device.json"), map[string]string{"identity": "synthetic"}); err != nil {
		t.Fatal(err)
	}
	s.accounts = []*Account{{ID: "fixture", AppleID: "fixture@example.test", Dir: dir}}
	if w := workbenchRequest(t, s, "GET", "accounts", ""); w.Code != 200 {
		t.Fatalf("status %d", w.Code)
	}
	active, entries, err := s.workbenchRegistry(context.Background())
	if err != nil || !active || len(entries) != 1 {
		t.Fatalf("registry active=%v entries=%d error=%v", active, len(entries), err)
	}
	if entries[0].CreatedAt != "" {
		t.Fatal("unknown creation date replaced with migration time")
	}
	if err := saveRegistry(s.config.Dir, nil); err != nil {
		t.Fatal(err)
	}
	loaded, err := s.loadAccountRegistry()
	if err != nil || len(loaded) != 1 || loaded[0].ID != "fixture" {
		t.Fatal("legacy file replaced authoritative registry")
	}
	if err := s.saveAccountRegistry([]*registryEntry{}); err != nil {
		t.Fatal(err)
	}
	loaded, err = s.loadAccountRegistry()
	if err != nil || len(loaded) != 0 {
		t.Fatal("archive not persisted")
	}
	if _, err := os.Stat(filepath.Join(dir, "device.json")); err != nil {
		t.Fatal("device identity lost")
	}
	var status struct {
		Backups []any `json:"backups"`
	}
	if err := s.workbenchCall(context.Background(), map[string]any{"operation": "backup_status"}, &status); err != nil || len(status.Backups) != 1 {
		t.Fatal("pre-migration backup missing")
	}
}

func TestWorkbenchAdoptsLegacyIdentityWithoutMovingBeforeBackup(t *testing.T) {
	for _, filename := range []string{"session.json", "device.json"} {
		t.Run(filename, func(t *testing.T) {
			s := workbenchTestServer(t)
			path := filepath.Join(s.config.Dir, filename)
			if err := os.WriteFile(path, []byte(`{}`), 0600); err != nil {
				t.Fatal(err)
			}
			entries, err := s.loadAccountRegistry()
			if err != nil || len(entries) != 1 || entries[0].Dir != s.config.Dir {
				t.Fatalf("legacy adoption: %v, %v", entries, err)
			}
			if _, err := os.Stat(path); err != nil {
				t.Fatal("legacy identity moved before backup")
			}
			if _, err := os.Stat(registryPath(s.config.Dir)); !os.IsNotExist(err) {
				t.Fatal("legacy registry written before migration")
			}
		})
	}
}

func workbenchRequest(t *testing.T, s *Server, method, path, body string) *httptest.ResponseRecorder {
	t.Helper()
	r := httptest.NewRequest(method, s.URL()+"/api/workbench/"+path, strings.NewReader(body))
	r.Header.Set("X-App-Token", s.token)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	s.ServeHTTP(w, r)
	return w
}

func TestWorkbenchProfileFreezesBaselineAndRedactsKeys(t *testing.T) {
	s := workbenchTestServer(t)
	t.Setenv("SMS_API_KEY_HERO", "fixture-secret-key")
	w := workbenchRequest(t, s, "GET", "profile", "")
	if w.Code != 200 || strings.Contains(w.Body.String(), "fixture-secret-key") {
		t.Fatalf("profile status %d", w.Code)
	}
	var profile map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &profile); err != nil {
		t.Fatal(err)
	}
	registration := profile["registration"].(map[string]any)
	if registration["browser_mode"] != "forge" || registration["captcha_solver"] != "yes" || registration["account_country"] != "US" {
		t.Fatal("baseline changed")
	}
	backup := profile["backup"].(map[string]any)
	if backup["retention"] != float64(2) {
		t.Fatal("retention must be two")
	}
	roundtrip, _ := json.Marshal(map[string]any{"profile": profile})
	if response := workbenchRequest(t, s, "POST", "profile", string(roundtrip)); response.Code != 200 {
		t.Fatalf("default profile roundtrip: %d %s", response.Code, response.Body.String())
	}
	registration["captcha_solver"] = "manual"
	body, _ := json.Marshal(map[string]any{"profile": profile})
	w = workbenchRequest(t, s, "POST", "profile", string(body))
	if w.Code != 409 || !strings.Contains(w.Body.String(), "registration_baseline_required") {
		t.Fatalf("manual mode response: %d %s", w.Code, w.Body.String())
	}
}

func TestWorkbenchRejectsPurchaseWithoutServerPermission(t *testing.T) {
	s := workbenchTestServer(t)
	w := workbenchRequest(t, s, "POST", "batches", `{"requestKey":"fixture-request","kind":"create","count":2}`)
	if w.Code != 409 || !strings.Contains(w.Body.String(), "purchase_disabled") {
		t.Fatalf("purchase response: %d %s", w.Code, w.Body.String())
	}
	w = workbenchRequest(t, s, "GET", "batches", "")
	if w.Code != 200 || strings.TrimSpace(w.Body.String()) != "[]" {
		t.Fatal("rejected purchase created tasks")
	}
}

func TestWorkbenchDoesNotMigrateUnreadableRegistryAsEmpty(t *testing.T) {
	s := workbenchTestServer(t)
	s.registryNote = "synthetic unreadable registry"
	response := workbenchRequest(t, s, "GET", "accounts", "")
	if response.Code != 409 || !strings.Contains(response.Body.String(), "registry_unavailable_requires_review") {
		t.Fatal("unreadable registry presented as empty")
	}
	active, _, err := s.workbenchRegistry(context.Background())
	if err != nil || active {
		t.Fatal("unreadable registry migrated")
	}
}

func TestWorkbenchAccountCredentialsAndProxyComeFromBoundInput(t *testing.T) {
	s := workbenchTestServer(t)
	account := &Account{ID: "fixture-account", AppleID: "fixture@example.test", Dir: t.TempDir(), CreatedAt: "2026-11-29T00:00:00Z"}
	s.accounts = []*Account{account}
	input := map[string]any{"email": account.AppleID, "password": "synthetic-password", "account_country": "US", "browser_mode": "local",
		"local_browser_proxy": "http://127.0.0.1:12345", "sms": map[string]string{"phone": "5550100", "phonecc": "US", "activation": "fixture-order"}}
	if err := writeRegisterJSON(filepath.Join(account.Dir, "input.json"), input); err != nil {
		t.Fatal(err)
	}
	w := workbenchRequest(t, s, "GET", "accounts", "")
	if w.Code != 200 {
		t.Fatalf("account status %d", w.Code)
	}
	var accounts []map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &accounts); err != nil {
		t.Fatal(err)
	}
	if len(accounts) != 1 || accounts[0]["password"] != "synthetic-password" {
		t.Fatal("saved password unavailable")
	}
	metadata := accounts[0]["metadata"].(map[string]any)
	if metadata["phone"] != "5550100" || metadata["registrationProxy"] != "http://127.0.0.1:12345" {
		t.Fatal("task binding was lost")
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("credentials may be cached")
	}
}

func TestWorkbenchCatalogCannotPurchase(t *testing.T) {
	s := workbenchTestServer(t)
	w := workbenchRequest(t, s, "POST", "catalog", `{"action":"buyPhone"}`)
	if w.Code != 409 || !strings.Contains(w.Body.String(), "read_only_catalog_required") {
		t.Fatalf("catalog response: %d %s", w.Code, w.Body.String())
	}
}

func TestWorkbenchSchedulerLockExcludesSecondService(t *testing.T) {
	path := filepath.Join(t.TempDir(), "scheduler.lock")
	first, err := lockWorkbenchScheduler(path)
	if err != nil {
		t.Fatal(err)
	}
	second, err := lockWorkbenchScheduler(path)
	if err == nil {
		second()
		first()
		t.Fatal("two schedulers acquired the same workspace")
	}
	first()
	third, err := lockWorkbenchScheduler(path)
	if err != nil {
		t.Fatal(err)
	}
	third()
}

func TestWorkbenchServesNewHomeAndLegacyControls(t *testing.T) {
	s := workbenchTestServer(t)
	for _, item := range []struct{ path, contains string }{
		{"/", "账户管理"}, {"/legacy", "设备控制台"}, {"/workbench.js", "workbench/batches"}, {"/workbench.css", "grid-template-columns"},
	} {
		r := httptest.NewRequest("GET", s.URL()+item.path, nil)
		w := httptest.NewRecorder()
		s.ServeHTTP(w, r)
		if w.Code != 200 || !strings.Contains(w.Body.String(), item.contains) {
			t.Fatalf("missing asset %s", item.path)
		}
		if item.path == "/" && (!strings.Contains(w.Body.String(), s.token) || strings.Contains(w.Body.String(), "__APP_TOKEN__")) {
			t.Fatal("home capability missing")
		}
	}
}
