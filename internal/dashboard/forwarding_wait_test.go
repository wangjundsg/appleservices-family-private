package dashboard

import "testing"

func TestForwardWaitingReasonPreservesAmbiguousWrites(t *testing.T) {
	for _, reason := range []string{"forward_hme_unavailable", "forward_bound_mailbox_unavailable", "account_not_activated"} {
		if forwardWaitingReason(reason) != reason {
			t.Fatal("known prerequisite did not wait")
		}
	}
	for _, reason := range []string{"forward_switch_requires_readback", "forward_contact_send_requires_readback", "forward_hme_credentials_rejected", "account_protected"} {
		if forwardWaitingReason(reason) != "" {
			t.Fatal("unknown mutation or terminal rejection was made resumable")
		}
	}
	if forwardWaitingReason("forward_source_http_409:external_receipt_draining") != "forward_receipt_draining" {
		t.Fatal("drain receipt was not made durable")
	}
	if forwardWaitingReason("forward_source_http_409:forward_business_tasks_active") != "forward_receipt_draining" {
		t.Fatal("50694 drain must preserve the task")
	}
}
