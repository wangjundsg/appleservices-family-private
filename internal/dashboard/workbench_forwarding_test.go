package dashboard

import (
	"context"
	"github.com/Laky-64/appleservices/icloud"
	"github.com/Laky-64/appleservices/nativeadi"
	"testing"
)

func TestForwardRequiresSelectedReadbackNotCandidate(t *testing.T) {
	info := &icloud.HideMyEmailInfo{SelectedForward: "old@example.test", ForwardToEmails: []string{"new@example.test"}}
	if !forwardCandidate(info, "NEW@example.test") || forwardTarget(info, "new@example.test") {
		t.Fatal("contact verification counted as forwarding success")
	}
	info.SelectedForward = "new@example.test"
	if !forwardTarget(info, "NEW@example.test") {
		t.Fatal("selected target not recognized")
	}
}

func TestForwardPreflightDoesNotHoldLocalCodeGate(t *testing.T) {
	s, account := stoppedCodeFixture(t)
	if !s.forwardingWorkerIdle(account) {
		t.Fatal("idle account rejected")
	}
	result := s.stoppedAccountCode(context.Background(), account, func(context.Context, nativeadi.Config) (string, error) { return "123456", nil })
	if !result.OK {
		t.Fatalf("forward preflight prevented local verification: %s", result.Stage)
	}
	s.launchMu.Lock()
	defer s.launchMu.Unlock()
	if s.forwardingWorkerIdle(account) {
		t.Fatal("concurrent launch was ignored")
	}
}
