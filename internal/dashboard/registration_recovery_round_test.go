package dashboard

import (
	"path/filepath"
	"strings"
	"testing"
)

func TestHandoffRecoveryCannotSkipUnknownPriorRound(t *testing.T) {
	for _, prior := range []string{"", "intent"} {
		s := registerTestServer(t)
		folder := registerFixture(t, s, pipelineReceipt{Stage: "terms", Status: "needs_review", AccountCreated: true})
		_ = writeRegisterJSON(filepath.Join(folder, "input.json"), handoffInput{Email: "owner@example.test", Handoff: "dashboard"})
		_ = writeRegisterJSON(filepath.Join(folder, "handoff-actions.json"), map[string]handoffReceipt{"restart-activation:1": {State: prior}})
		response := registerTestCall(s, "POST", "/api/register/"+testRegisterID+"/handoff", `{"action":"restart-activation","recovery":2}`)
		if !strings.Contains(response.Body.String(), `"state":"unknown"`) {
			t.Fatal(response.Body.String())
		}
		var receipts map[string]handoffReceipt
		_ = readRegisterJSON(filepath.Join(folder, "handoff-actions.json"), &receipts)
		if _, exists := receipts["restart-activation:2"]; exists {
			t.Fatal("started a new round with unresolved prior start")
		}
	}
}

func TestHandoffSMSRequiresMatchingSuccessfulRecoveryRound(t *testing.T) {
	s := registerTestServer(t)
	folder := registerFixture(t, s, pipelineReceipt{Stage: "gsa", Status: "running", AccountCreated: true})
	_ = writeRegisterJSON(filepath.Join(folder, "input.json"), handoffInput{Email: "owner@example.test", Handoff: "dashboard"})
	_ = writeRegisterJSON(filepath.Join(folder, "handoff-actions.json"), map[string]handoffReceipt{"restart-activation:1": {State: "succeeded"}})
	response := registerTestCall(s, "POST", "/api/register/"+testRegisterID+"/handoff", `{"action":"sms-restart","recovery":2,"code":"123456"}`)
	if !strings.Contains(response.Body.String(), `"state":"unknown"`) {
		t.Fatal(response.Body.String())
	}
	var receipts map[string]handoffReceipt
	_ = readRegisterJSON(filepath.Join(folder, "handoff-actions.json"), &receipts)
	if _, exists := receipts["sms-restart:2"]; exists {
		t.Fatal("OTP was submitted to wrong recovery")
	}
}
