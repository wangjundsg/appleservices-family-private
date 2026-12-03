package dashboard

import (
	"context"
	"encoding/json"
	"os/exec"
	"path/filepath"
	"testing"

	"github.com/Laky-64/appleservices/icloud"
)

func TestBackendReadbackObservesAppleAfterBoundHistoryAndRejectsMismatch(t *testing.T) {
	python, err := exec.LookPath("python")
	if err != nil {
		t.Skip("Python unavailable")
	}
	s := backendFixture(t)
	s.config.Python = python
	s.config.RepoRoot, _ = filepath.Abs(filepath.Join("..", ".."))
	a := &Account{ID: "fixture", AppleID: "fixture@example.test", Dir: s.config.Dir}
	s.accounts = []*Account{a}
	script := `import sys,json
from workbench_store import Store
from workbench_forwarding import reserve,confirm
s=Store(sys.argv[1]);s.account('fixture','fixture@example.test','','US',sys.argv[2])
c={'url':'http://127.0.0.1:1','key':'fixture'}
s.create_batch('readback-fixture','forward',1,{'forwarding':{'provider':'domain','selector':'example.test','client':c,'receiptClient':c,'businessClient':c}},['fixture'])
t=s.claim();b=reserve(s,t['id'],[])
with s.transaction() as db: db.execute('INSERT INTO forwarding_resource_mappings VALUES(?,?,?,?)',('fixture','remote-fixture',c['url'],1))
confirm(s,t['id'],b['address'],'')
print(json.dumps({'operation':t['id'],'address':b['address']}))`
	cmd := exec.Command(python, "-X", "utf8", "-c", script, s.workbenchRoot(), a.Dir)
	cmd.Dir = filepath.Join(s.config.RepoRoot, "tools", "apple-pipeline")
	raw, err := cmd.Output()
	if err != nil {
		t.Fatal("isolated ledger setup failed", err)
	}
	var bound struct{ Operation, Address string }
	if json.Unmarshal(raw, &bound) != nil {
		t.Fatal("invalid fixture result")
	}
	observations := 0
	observe := func(context.Context, *Account) (*icloud.HideMyEmailInfo, error) {
		observations++
		return &icloud.HideMyEmailInfo{SelectedForward: bound.Address}, nil
	}
	proof, err := s.readForwarding(context.Background(), a.ID, bound.Operation, observe)
	if err != nil || proof.AccountID != "remote-fixture" || proof.Operation != bound.Operation || proof.Observed != bound.Address || proof.ObservedAt.IsZero() {
		t.Fatal("bound observation missing", err)
	}
	if _, err := s.readForwarding(context.Background(), a.ID, "wrong-operation", observe); err == nil {
		t.Fatal("unbound operation accepted")
	}
	if observations != 1 {
		t.Fatal("unbound operation contacted Apple")
	}
	if _, err := s.readForwarding(context.Background(), a.ID, bound.Operation, func(context.Context, *Account) (*icloud.HideMyEmailInfo, error) {
		return &icloud.HideMyEmailInfo{SelectedForward: "other@example.test"}, nil
	}); err == nil {
		t.Fatal("ledger target substituted for actual Apple observation")
	}
}
