package dashboard

import (
	"github.com/Laky-64/appleservices/internal/control"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestManualBridgeUsesStoredCodeAndDurableFamily(t *testing.T) {
	s, a := stoppedCodeFixture(t)
	f := control.FamilyInfo{Member: true, Self: 1, Organizers: 1, StorageKnown: true, StorageParticipating: true, StorageAvailable: true, StorageEnabled: true, StorageBytes: 50 << 30}
	if err := writeSafeCache(familyCachePath(a), familyCacheRecord{Version: 1, AccountID: a.ID, CheckedAt: time.Now().Add(-24 * time.Hour), Family: f}); err != nil {
		t.Fatal(err)
	}
	if ready, reason := s.mailBridgeExportEligibility(a, true); !ready {
		t.Fatalf("stopped/stale receipt rejected: %s", reason)
	}
	os.WriteFile(filepath.Join(a.Dir, "account-guard.json"), []byte(`{"version":1,"blocked":true}`), 0600)
	if ready, reason := s.mailBridgeExportEligibility(a, true); ready || reason != "account_protected" {
		t.Fatal("disabled account exported")
	}
}
