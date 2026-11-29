package dashboard

import (
	"github.com/Laky-64/appleservices/internal/control"
	"testing"
)

func TestUSRenewalRequiresUSPlanAndExplicitFalse(t *testing.T) {
	for _, tc := range []struct {
		sub  *control.SubscriptionInfo
		want bool
	}{
		{nil, false}, {&control.SubscriptionInfo{Present: true, CN50GB: true}, false},
		{&control.SubscriptionInfo{Present: true, US50GB: true, AutoRenew: true}, false},
		{&control.SubscriptionInfo{Present: true, US50GB: true}, true},
	} {
		flow := registrationFamilyFlow{account: &Account{}, input: handoffInput{Family: registrationFamily{Role: "organizer", Region: "US", AcceptSubscription: true}}, worker: func(action string) control.Result {
			if action != "storage-cancel-auto-renew" {
				t.Fatal(action)
			}
			return control.Result{OK: true, Subscription: tc.sub}
		}}
		if got := flow.run("subscription-cancel", "")["ok"] == true; got != tc.want {
			t.Fatalf("got %v want %v", got, tc.want)
		}
	}
}

func TestManualBridgeDeniesUnselectedAccount(t *testing.T) {
	s := &Server{config: Config{Dir: t.TempDir(), Python: "missing-fixture-python"}}
	if ready, reason := s.mailBridgeStatus(&Account{ID: "unselected"}); ready || reason != "manual_import_required" {
		t.Fatalf("unexpected gate: %v %s", ready, reason)
	}
}

func TestCommerceReceiptUsesExactLatestStage(t *testing.T) {
	rows := []map[string]any{{"stage": "gift-card-preflight", "verified": true}, {"stage": "gift-card-returned", "verified": false}}
	if commerceReceipt(rows, "returned") != nil {
		t.Fatal("preflight became purchase receipt")
	}
	if commerceReceipt(rows, "gift-card-returned")["verified"] != false {
		t.Fatal("unverified redemption accepted")
	}
}
