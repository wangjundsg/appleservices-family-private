package dashboard

import (
	"context"
	"encoding/json"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	appleservices "github.com/Laky-64/appleservices"
	"github.com/Laky-64/appleservices/icloud"
	"github.com/Laky-64/appleservices/internal/control"
)

func productionFixture(t *testing.T) (*Server, *Account) {
	t.Helper()
	s := workbenchTestServer(t)
	if err := s.acquireBackendOwner(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := s.CloseBackend(context.Background()); err != nil {
			t.Error(err)
		}
	})
	a := &Account{ID: "fixture", AppleID: "fixture@example.test", Dir: s.config.Dir}
	s.accounts = []*Account{a}
	saved := appleservices.Session{AppleID: a.AppleID, DSID: "fixture"}
	accepted := acceptedICloudCheckpoint{Session: appleservices.Session{AppleID: a.AppleID, DSID: "icloud-fixture", Tokens: map[string]string{"mmeAuthToken": "fixture"}}, ADSID: saved.DSID, ServiceData: map[string]any{}}
	for name, value := range map[string]any{"session.json": saved, "icloud-accepted.json": accepted} {
		if err := writeRegisterJSON(filepath.Join(a.Dir, name), value); err != nil {
			t.Fatal(err)
		}
	}
	if !acceptedCheckpointReady(a.Dir, a.AppleID) {
		t.Fatal("fixture checkpoint invalid")
	}
	return s, a
}

func TestProductionEntitlementIndependentPaidAndFamily(t *testing.T) {
	s, a := productionFixture(t)
	if _, err := writeStorageCache(a, &icloud.StorageInfo{TotalBytes: 50 << 30, PaidBytes: 50 << 30}); err != nil {
		t.Fatal(err)
	}
	r := s.productionAccount(a)
	if !r.Ready || r.EntitlementSource != "paid" || r.FamilyRole != "none" {
		t.Fatalf("paid entitlement rejected: %+v", r)
	}
	if !reflect.DeepEqual(r.DefaultInterfaces, []string{"icloud_web", "apple_account"}) {
		t.Fatal("independent paid account must default to both interfaces")
	}
	if _, err := writeStorageCache(a, &icloud.StorageInfo{TotalBytes: 50 << 30}); err != nil {
		t.Fatal(err)
	}
	if s.productionAccount(a).Ready {
		t.Fatal("quota alone fabricated entitlement")
	}
	f := &control.FamilyInfo{Member: true, StorageKnown: true, StorageParticipating: true, StorageAvailable: true, StorageEnabled: true}
	if _, err := writeFamilyCache(a, f); err != nil {
		t.Fatal(err)
	}
	r = s.productionAccount(a)
	if !r.Ready || r.EntitlementSource != "family" || !reflect.DeepEqual(r.DefaultInterfaces, []string{"icloud_web"}) {
		t.Fatal("family entitlement missing")
	}
	f.Organizer = true
	writeFamilyCache(a, f)
	if !reflect.DeepEqual(s.productionAccount(a).DefaultInterfaces, []string{"icloud_web", "apple_account"}) {
		t.Fatal("organizer defaults missing")
	}
	writeRegisterJSON(filepath.Join(a.Dir, storageCacheFile), storageCacheRecord{Version: 1, AccountID: a.ID, CheckedAt: time.Now().Add(-time.Hour), Storage: &icloud.StorageInfo{TotalBytes: 50 << 30, PaidBytes: 50 << 30}})
	if r = s.productionAccount(a); r.Ready || r.Entitlement != "stale" {
		t.Fatal("stale entitlement admitted")
	}
}

func TestProductionPasswordIdentityAndRoleIndependentHostBoundary(t *testing.T) {
	s, a := productionFixture(t)
	ctx := context.Background()
	if err := s.workbenchCall(ctx, map[string]any{"operation": "import_accounts", "accounts": []map[string]any{{"id": a.ID, "email": a.AppleID, "password": "fixture-password", "region": "US", "device_dir": a.Dir}}}, nil); err != nil {
		t.Fatal(err)
	}
	password, err := s.ProductionPassword(ctx, a.ID, a.AppleID)
	if err != nil || password != "fixture-password" {
		t.Fatal("saved password unavailable without family")
	}
	if value, err := s.ProductionPassword(ctx, a.ID, "other@example.test"); err == nil || value != "" {
		t.Fatal("cross-account password exposed")
	}
	if value, err := s.DevicePassword(ctx, a.ID, a.AppleID); err == nil || value != "" {
		t.Fatal("legacy bridge authorization bypassed")
	}
	rows, err := s.ProductionAccounts(ctx)
	if err != nil || len(rows) != 1 {
		t.Fatal("production accounts unavailable")
	}
	data, _ := json.Marshal(rows)
	if strings.Contains(string(data), "fixture-password") || strings.Contains(string(data), `"password"`) {
		t.Fatal("list exposed password")
	}
}

func TestProductionFamilyPreviewAndCapabilitiesAreReadOnly(t *testing.T) {
	s, a := productionFixture(t)
	ctx := context.Background()
	writeFamilyCache(a, &control.FamilyInfo{EligibilityKnown: true, Eligible: true})
	s.workbenchCall(ctx, map[string]any{"operation": "import_accounts", "accounts": []map[string]any{{"id": a.ID, "email": a.AppleID, "region": "CN", "device_dir": a.Dir}}}, nil)
	result, err := s.previewFamily(ctx, familyPreviewInput{Accounts: []string{a.ID}})
	if err != nil || result["mutated"] != false || result["requiresLivePreflight"] != true {
		t.Fatal("preview unavailable")
	}
	items := result["items"].([]map[string]any)
	if len(items) != 1 || items[0]["region"] != "CN" || items[0]["eligible"] != true {
		t.Fatal("CN preview wrong")
	}
	var batches []any
	if err := s.workbenchCall(ctx, map[string]any{"operation": "batches"}, &batches); err != nil || len(batches) != 0 {
		t.Fatal("preview created tasks")
	}
	w := workbenchRequest(t, s, "GET", "capabilities", "")
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"concurrencyMax":4`) {
		t.Fatal("capability missing")
	}
	if err := s.initializeWorkbench(ctx); err != nil {
		t.Fatal(err)
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "create_batch", "kind": "verify", "count": 1, "requestKey": "preview-busy-fixture", "accounts": []string{a.ID}}, nil); err != nil {
		t.Fatal(err)
	}
	result, err = s.previewFamily(ctx, familyPreviewInput{Accounts: []string{a.ID}})
	if err != nil {
		t.Fatal(err)
	}
	items = result["items"].([]map[string]any)
	if items[0]["eligible"] != false || items[0]["reason"] != "account_task_active" {
		t.Fatal("busy account presented as family eligible")
	}
}

func TestProductionCreationHTTPFreezesSelections(t *testing.T) {
	s := workbenchTestServer(t)
	s.config.AllowPurchase = true
	profile := map[string]any{
		"registration":   map[string]any{"browser_mode": "local", "account_country": "US", "captcha_solver": "yes", "egress_mode": "local", "page_locale": "en-US", "local_browser_proxy": "http://127.0.0.1:12345"},
		"resources":      map[string]any{"heroKey": "fixture", "otpGmailKey": "fixture", "captchaKey": "fixture"},
		"phoneCountries": []map[string]any{{"provider": "hero", "service": "wx", "id": "1", "iso": "US"}},
		"mailWarehouses": []int{2}, "backup": map[string]int{"retention": 2, "intervalMinutes": 60},
	}
	if err := s.workbenchCall(context.Background(), map[string]any{"operation": "save_profile", "profile": profile}, nil); err != nil {
		t.Fatal(err)
	}
	w := workbenchRequest(t, s, "POST", "batches", `{"requestKey":"http-selection-fixture","kind":"create","count":2,"concurrency":2,"mailWarehouses":[4],"phoneCountries":[{"provider":"hero","service":"wx","id":"2","iso":"GB"}],"proxyNodeId":"","forwardAfterActivation":false}`)
	if w.Code != 200 {
		t.Fatalf("creation route rejected: %d %s", w.Code, w.Body.String())
	}
	var task workbenchTask
	if err := s.workbenchCall(context.Background(), map[string]any{"operation": "claim"}, &task); err != nil {
		t.Fatal(err)
	}
	if task.Snapshot["concurrency"] != float64(2) || task.Snapshot["forwardAfterActivation"] != false {
		t.Fatal("HTTP selections not frozen")
	}
	if values := task.Snapshot["mailWarehouses"].([]any); len(values) != 1 || values[0] != float64(4) {
		t.Fatal("mail selection lost")
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("creation response cacheable")
	}
}
