package dashboard

import (
	"github.com/Laky-64/appleservices/internal/control"
	"testing"
)

func TestFamilyAutoRequiresLiveEligibility(t *testing.T) {
	good := control.Result{OK: true, Family: &control.FamilyInfo{EligibilityKnown: true, Eligible: true}}
	for _, tc := range []struct {
		active, online bool
		live           control.Result
		want           string
	}{
		{false, true, good, "account_not_activated"}, {true, false, good, "worker_unavailable"}, {true, true, control.Result{}, "family_preflight_required"}, {true, true, good, "eligible"},
		{true, true, control.Result{OK: true, Family: &control.FamilyInfo{Member: true}}, "family_existing_membership"},
	} {
		if got := familyCandidateReason(tc.active, tc.online, tc.live); got != tc.want {
			t.Fatalf("%s != %s", got, tc.want)
		}
	}
}
func TestBillingRejectionRequiresIndependentAbsence(t *testing.T) {
	row := map[string]any{"stage": "returned", "apple-code": "3017", "quota-read-success": true, "paid-bytes": float64(0), "subscription": map[string]any{"present": false}}
	if !commerceBillingRejected([]map[string]any{row}) {
		t.Fatal("definite rejection not recognized")
	}
	for _, key := range []string{"apple-code", "quota-read-success", "paid-bytes", "subscription"} {
		copy := map[string]any{}
		for k, v := range row {
			if k != key {
				copy[k] = v
			}
		}
		if commerceBillingRejected([]map[string]any{copy}) {
			t.Fatal("missing readback allowed retry", key)
		}
	}
}
