package dashboard

// Only known missing prerequisites wait. Unknown external writes still require readback.
func forwardWaitingReason(reason string) string {
	switch reason {
	case "forward_hme_unavailable", "account_not_activated", "account_password_required",
		"forward_hme_read_required", "forward_bound_mailbox_unavailable",
		"forward_source_unavailable", "forward_source_rate_limited", "forward_receipt_bridge_required",
		"forward_source_not_configured",
		"forward_mapping_unavailable":
		return reason
	case "forward_source_http_409:external_receipt_draining",
		"forward_source_http_409:forward_business_tasks_active",
		"forward_source_http_409:external_receipt_account_busy",
		"forward_source_http_409:external_receipt_pool_busy",
		"forward_source_http_409:external_receipt_scan_busy":
		return "forward_receipt_draining"
	}
	return ""
}
