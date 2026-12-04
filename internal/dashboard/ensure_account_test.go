package dashboard

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
)

func ensureFixture(t *testing.T) *Server {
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
	s.config.Worker, _ = os.Executable()
	return s
}

func TestEnsureAccountConcurrentIdentityAndRestartReadback(t *testing.T) {
	s := ensureFixture(t)
	var calls atomic.Int32
	start := func(ctx context.Context, a *Account, creds credentials) control.Result {
		calls.Add(1)
		if ctx.Value(ensureAccountStartKey{}) != true || creds.AppleID != a.AppleID || creds.Password != "fixture-password" {
			t.Error("wrong authentication context")
		}
		return control.Result{OK: true, WorkerPID: os.Getpid()}
	}
	var wg sync.WaitGroup
	results := make(chan EnsureAccountResult, 6)
	for i := 0; i < 6; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r, err := s.ensureAccount(context.Background(), "fixture-operation", " Imported@Example.Test ", "fixture-password", start)
			if err != nil {
				t.Error(err)
				return
			}
			results <- r
		}()
	}
	wg.Wait()
	close(results)
	var workspace string
	for r := range results {
		if r.WorkspaceID == "" || r.Stage != "starting" || r.Ready || r.AppleID != "imported@example.test" {
			t.Fatalf("unexpected identity/state: %+v", r)
		}
		if workspace != "" && workspace != r.WorkspaceID {
			t.Fatal("duplicate workspace")
		}
		workspace = r.WorkspaceID
	}
	if calls.Load() != 1 || len(s.accounts) != 1 {
		t.Fatal("duplicate authentication or directory")
	}
	if _, err := s.ensureAccount(context.Background(), "fixture-operation", "other@example.test", "fixture-password", start); err == nil || err.Error() != "ensure_account_idempotency_conflict" {
		t.Fatal("key reused across identities")
	}
	if err := s.CloseBackend(context.Background()); err != nil {
		t.Fatal(err)
	}
	restarted, err := newServer(s.config)
	if err != nil {
		t.Fatal(err)
	}
	if err := restarted.acquireBackendOwner(); err != nil {
		t.Fatal(err)
	}
	defer restarted.CloseBackend(context.Background())
	r, err := restarted.ensureAccount(context.Background(), "another-stable-operation", "imported@example.test", "", start)
	if err != nil || r.WorkspaceID != workspace || calls.Load() != 1 {
		t.Fatalf("restart replayed authentication: %v", err)
	}
	files, _ := filepath.Glob(filepath.Join(s.ensureAccountRoot(), "*.json"))
	for _, file := range files {
		data, err := os.ReadFile(file)
		if err != nil || strings.Contains(string(data), "fixture-password") || strings.Contains(string(data), "fixture-operation") {
			t.Fatal("receipt leaked credentials or raw operation key")
		}
	}
}

func TestEnsureAccountUnknownCreationAndStartNeverReplay(t *testing.T) {
	for _, phase := range []string{"allocating", "bound", "start_intent", "started", "needs_review"} {
		t.Run(phase, func(t *testing.T) {
			s := ensureFixture(t)
			if err := os.MkdirAll(s.ensureAccountRoot(), 0700); err != nil {
				t.Fatal(err)
			}
			r := ensureAccountReceipt{AppleID: "unknown@example.test", Phase: phase}
			if phase != "allocating" {
				_, id := s.addAccountWorkspace(credentials{AppleID: r.AppleID, Password: "fixture-password"})
				if id == "" {
					t.Fatal("fixture workspace missing")
				}
				r.WorkspaceID = id
			}
			if err := writeRegisterJSON(filepath.Join(s.ensureAccountRoot(), "account-"+ensureAccountHash(r.AppleID)+".json"), r); err != nil {
				t.Fatal(err)
			}
			result, err := s.ensureAccount(context.Background(), "unknown-operation", r.AppleID, "fixture-password", func(context.Context, *Account, credentials) control.Result {
				t.Fatal("replayed unknown operation")
				return control.Result{}
			})
			if err != nil || result.Stage != "needs_review" || result.WorkspaceID != r.WorkspaceID {
				t.Fatalf("bad readback: %+v %v", result, err)
			}
			if phase == "allocating" && len(s.accounts) != 0 {
				t.Fatal("recreated unknown workspace")
			}
		})
	}
}

func TestEnsureAccountReadsExistingVerificationAndPreservesIdentity(t *testing.T) {
	s := ensureFixture(t)
	_, id := s.addAccountWorkspace(credentials{AppleID: "existing@example.test", Password: "fixture-password"})
	a := s.lookup(id)
	if a == nil {
		t.Fatal("fixture account missing")
	}
	before, err := os.ReadFile(filepath.Join(a.Dir, "device.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := writeRegisterJSON(filepath.Join(a.Dir, "runtime.json"), Status{Running: true, PID: os.Getpid(), VerificationRequired: true, State: "awaiting_sms", UpdatedAt: time.Now()}); err != nil {
		t.Fatal(err)
	}
	never := func(context.Context, *Account, credentials) control.Result {
		t.Fatal("restarted running worker")
		return control.Result{}
	}
	r, err := s.ensureAccount(context.Background(), "existing-operation", a.AppleID, "fixture-password", never)
	if err != nil || r.WorkspaceID != id || !r.NeedsVerification || r.Stage != "verification_required" || r.Ready {
		t.Fatalf("verification lost: %+v %v", r, err)
	}
	if got := s.workbenchPassword(context.Background(), id); got != "fixture-password" {
		t.Fatal("saved credential unavailable to existing activation")
	}
	r, err = s.ensureAccount(context.Background(), "existing-operation", a.AppleID, "replacement-fixture-password", never)
	if err != nil || !r.NeedsVerification || s.workbenchPassword(context.Background(), id) != "fixture-password" {
		t.Fatal("idempotent lookup overwrote existing password")
	}
	after, _ := os.ReadFile(filepath.Join(a.Dir, "device.json"))
	if string(before) != string(after) || !s.config.ManualStart {
		t.Fatal("identity or manual lifecycle changed")
	}
	encoded, _ := json.Marshal(r)
	if strings.Contains(string(encoded), "password") {
		t.Fatal("secret in host return")
	}
}

func TestEnsureAccountFailClosedAndProtected(t *testing.T) {
	s := ensureFixture(t)
	never := func(context.Context, *Account, credentials) control.Result {
		t.Fatal("unexpected start")
		return control.Result{}
	}
	for _, input := range [][2]string{{"short", "person@example.test"}, {"valid-key", "Display <person@example.test>"}, {"valid-key", "not-an-email"}} {
		if _, err := s.ensureAccount(context.Background(), input[0], input[1], "fixture-password", never); err == nil {
			t.Fatal("invalid identity accepted")
		}
	}
	if len(s.accounts) != 0 {
		t.Fatal("validation created account")
	}
	s.accounts = []*Account{{ID: "legacy", Name: "legacy", Dir: t.TempDir()}}
	if _, err := s.ensureAccount(context.Background(), "legacy-key", "legacy@example.test", "fixture-password", never); err == nil || err.Error() != "ensure_account_identity_unverified" {
		t.Fatal("display name fabricated identity")
	}
	s.accounts = nil
	_, id := s.addAccountWorkspace(credentials{AppleID: "protected@example.test", Password: "fixture-password"})
	a := s.lookup(id)
	if a == nil {
		t.Fatal("fixture account missing")
	}
	if err := writeRegisterJSON(filepath.Join(a.Dir, accountguard.FileName), accountguard.Record{Version: 1, Blocked: true, Reason: "fixture"}); err != nil {
		t.Fatal(err)
	}
	r, err := s.ensureAccount(context.Background(), "protected-key", a.AppleID, "fixture-password", never)
	if err != nil || r.Stage != "blocked" || r.WorkspaceID != id {
		t.Fatalf("guard bypassed: %+v %v", r, err)
	}
	if err := s.CloseBackend(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, err := s.EnsureAccount(context.Background(), "closed-operation", a.AppleID, "fixture-password"); err == nil || err.Error() != "apple_backend_stopping" {
		t.Fatal("shutdown admitted operation")
	}
}

func TestEnsureStartDoesNotReconnectWorkerBeforeRuntimePublication(t *testing.T) {
	s := ensureFixture(t)
	_, id := s.addAccountWorkspace(credentials{AppleID: "starting@example.test", Password: "fixture-password"})
	a := s.lookup(id)
	if a == nil {
		t.Fatal("fixture account missing")
	}
	s.launchedWorkers = map[string]int{a.Dir: os.Getpid()}
	s.provisionMacPush = func(context.Context, string) error { t.Fatal("reprovisioned live worker"); return nil }
	r := s.startAccount(context.WithValue(context.Background(), ensureAccountStartKey{}, true), a, credentials{AppleID: a.AppleID, Password: "fixture-password"})
	if !r.OK || r.Stage != "existing_worker" {
		t.Fatalf("missed startup window: %+v", r)
	}
	files, _ := filepath.Glob(filepath.Join(a.Dir, "activation-before-restart-*"))
	if len(files) != 0 {
		t.Fatal("archived an ongoing authentication")
	}
}

func TestEnsureAccountRecoversWorkspaceAfterLostCreationReceipt(t *testing.T) {
	s := ensureFixture(t)
	_, id := s.addAccountWorkspace(credentials{AppleID: "lost-reply@example.test", Password: "fixture-password"})
	if id == "" {
		t.Fatal("fixture workspace missing")
	}
	if err := os.MkdirAll(s.ensureAccountRoot(), 0700); err != nil {
		t.Fatal(err)
	}
	receipt := ensureAccountReceipt{AppleID: "lost-reply@example.test", Phase: "allocating"}
	path := filepath.Join(s.ensureAccountRoot(), "account-"+ensureAccountHash(receipt.AppleID)+".json")
	if err := writeRegisterJSON(path, receipt); err != nil {
		t.Fatal(err)
	}
	r, err := s.ensureAccount(context.Background(), "lost-reply-key", receipt.AppleID, "fixture-password", func(context.Context, *Account, credentials) control.Result {
		t.Fatal("replayed unknown creation")
		return control.Result{}
	})
	if err != nil || r.WorkspaceID != id || r.Stage != "needs_review" || len(s.accounts) != 1 {
		t.Fatalf("could not associate original workspace: %+v %v", r, err)
	}
	if err := os.WriteFile(path, []byte("invalid receipt"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := s.EnsureAccount(context.Background(), "lost-reply-key", receipt.AppleID, "fixture-password"); err == nil || err.Error() != "ensure_account_receipt_invalid" {
		t.Fatal("corrupt receipt allowed replay")
	}
}

func TestEnsureAccountPrerequisiteFailurePreservesEvidenceAndDoesNotRetry(t *testing.T) {
	s := ensureFixture(t)
	_, id := s.addAccountWorkspace(credentials{AppleID: "failed@example.test", Password: "fixture-password"})
	a := s.lookup(id)
	if a == nil {
		t.Fatal("fixture workspace missing")
	}
	if err := os.WriteFile(filepath.Join(a.Dir, "daemon.err.log"), []byte("synthetic failure evidence"), 0600); err != nil {
		t.Fatal(err)
	}
	s.provisionMacPush = func(context.Context, string) error { t.Fatal("network provisioning during fixture"); return nil }
	r, err := s.EnsureAccount(context.Background(), "failed-start-key", a.AppleID, "fixture-password")
	if err != nil || r.Stage != "needs_review" || r.Reason != "native-library" || r.WorkspaceID != id {
		t.Fatalf("lost prerequisite failure: %+v %v", r, err)
	}
	backups, _ := filepath.Glob(filepath.Join(a.Dir, "activation-before-restart-*", "daemon.err.log"))
	if len(backups) != 1 {
		t.Fatal("failure evidence was not preserved before fresh auth")
	}
	data, err := os.ReadFile(backups[0])
	if err != nil || string(data) != "synthetic failure evidence" {
		t.Fatal("failure evidence changed")
	}
	if _, err := s.EnsureAccount(context.Background(), "new-failed-start-key", a.AppleID, "fixture-password"); err != nil {
		t.Fatal(err)
	}
	backups, _ = filepath.Glob(filepath.Join(a.Dir, "activation-before-restart-*"))
	if len(backups) != 1 {
		t.Fatal("retried failed authentication")
	}
}

func TestEnsureAccountReadyRequiresLiveVerifiedDevice(t *testing.T) {
	s, a := productionFixture(t)
	s.config.Worker, _ = os.Executable()
	status := Status{Running: true, Authenticated: true, InstallationVisible: true, State: "online", PID: os.Getpid(), LastDeviceQueryAt: time.Now(), UpdatedAt: time.Now()}
	if err := writeRegisterJSON(filepath.Join(a.Dir, "runtime.json"), status); err != nil {
		t.Fatal(err)
	}
	never := func(context.Context, *Account, credentials) control.Result {
		t.Fatal("restarted verified account")
		return control.Result{}
	}
	r, err := s.ensureAccount(context.Background(), "ready-account-key", a.AppleID, "fixture-password", never)
	if err != nil || !r.Ready || r.Stage != "ready" {
		t.Fatalf("verified state lost: %+v %v", r, err)
	}
	status.Running = false
	if err := writeRegisterJSON(filepath.Join(a.Dir, "runtime.json"), status); err != nil {
		t.Fatal(err)
	}
	r, err = s.ensureAccount(context.Background(), "ready-account-key", a.AppleID, "", never)
	if err != nil || r.Ready || r.Stage != "needs_review" {
		t.Fatal("saved checkpoint fabricated online state")
	}
}
