package dashboard

import (
	"bytes"
	"context"
	"encoding/json"
	"os/exec"
	"path/filepath"
	"time"
)

func (s *Server) workbenchPassword(ctx context.Context, id string) string {
	var accounts []struct {
		ID       string `json:"id"`
		Password string `json:"password"`
	}
	if s.workbenchCall(ctx, map[string]any{"operation": "accounts"}, &accounts) != nil {
		return ""
	}
	for _, account := range accounts {
		if account.ID == id {
			return account.Password
		}
	}
	return ""
}

func (s *Server) executeWorkbenchActivation(ctx context.Context, task workbenchTask) {
	account := s.lookup(task.Account)
	if account == nil {
		s.finishWorkbench(ctx, task, "failed", "activate", "account_not_found", false)
		return
	}
	status := s.accountStatus(account)
	if status.Running && status.Authenticated && acceptedCheckpointReady(account.Dir, account.AppleID) {
		if status.InstallationVisible {
			s.finishWorkbench(ctx, task, "succeeded", "verify", "online_confirmed", false)
		} else {
			s.finishWorkbench(ctx, task, "needs_review", "device", "device_registration_unconfirmed", false)
		}
		return
	}
	if status.Running {
		s.finishWorkbench(ctx, task, "waiting", "authenticate", "account_worker_already_running", false)
		return
	}
	password := s.workbenchPassword(ctx, task.Account)
	if password == "" {
		s.finishWorkbench(ctx, task, "waiting", "authenticate", "account_password_required", false)
		return
	}
	var origin struct {
		JobID string `json:"job_id"`
	}
	if readRegisterJSON(filepath.Join(account.Dir, "registration-origin.json"), &origin) == nil && registerIDPattern.MatchString(origin.JobID) {
		s.executeWorkbenchActivationRecovery(ctx, task, origin.JobID)
		return
	}
	if err := archiveActivationAttempt(account.Dir); err != nil {
		s.finishWorkbench(ctx, task, "failed", "authenticate", "activation_evidence_archive_failed", true)
		return
	}
	var intent struct {
		Existing bool `json:"existing"`
	}
	if s.workbenchCall(ctx, map[string]any{"operation": "begin_operation", "id": task.ID, "step": "fresh-authentication"}, &intent) != nil || intent.Existing {
		s.finishWorkbench(ctx, task, "needs_review", "authenticate", "activation_start_requires_readback", false)
		return
	}
	result := s.startAccount(ctx, account, credentials{AppleID: account.AppleID, Password: password, TwoFactor: "sms"})
	if !result.OK {
		reason := result.Stage
		if reason == "" {
			reason = "activation_start_unconfirmed"
		}
		s.finishWorkbench(ctx, task, "needs_review", "authenticate", reason, false)
		return
	}
	_ = s.workbenchCall(ctx, map[string]any{"operation": "finish_operation", "id": task.ID, "step": "fresh-authentication", "result": map[string]any{"worker_pid": result.WorkerPID}}, nil)
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	deadline := time.NewTimer(10 * time.Minute)
	defer deadline.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-deadline.C:
			if status.Authenticated && acceptedCheckpointReady(account.Dir, account.AppleID) && !status.InstallationVisible {
				s.finishWorkbench(ctx, task, "needs_review", "device", "device_registration_unconfirmed", false)
			} else {
				s.finishWorkbench(ctx, task, "needs_review", "activate", "activation_confirmation_timeout", false)
			}
			return
		case <-ticker.C:
			status = s.accountStatus(account)
			stage := "activate"
			if status.VerificationRequired || status.State == "awaiting_sms" {
				stage = "verification_required"
			}
			_ = s.workbenchCall(ctx, map[string]any{"operation": "progress", "id": task.ID, "attempt": task.Attempt, "stage": stage}, nil)
			if status.Running && status.Authenticated && status.InstallationVisible && acceptedCheckpointReady(account.Dir, account.AppleID) {
				s.finishWorkbench(ctx, task, "succeeded", "verify", "online_confirmed", false)
				return
			}
			if status.State == "failed" {
				s.finishWorkbench(ctx, task, "needs_review", status.FailureStage, status.FailureReason, false)
				return
			}
		}
	}
}

// Registered accounts reuse the original resource-bound fresh-auth flow,
// including automatic SMS retrieval and durable recovery receipts.
func (s *Server) executeWorkbenchActivationRecovery(ctx context.Context, task workbenchTask, executor string) {
	data, _ := json.Marshal(map[string]any{"task": task, "executor": executor,
		"bridge": map[string]string{"url": s.URL() + "/api/register/" + executor + "/handoff", "token": s.token}})
	python := s.config.Python
	if python == "" {
		python = "python"
	}
	command := exec.Command(python, filepath.Join(s.config.RepoRoot, "tools", "apple-pipeline", "workbench_runner.py"), "--root", s.workbenchRoot(), "--panel-root", s.registerRoot())
	command.Dir, command.Stdin = s.config.RepoRoot, bytes.NewReader(data)
	configureProcess(command)
	if err := command.Start(); err != nil {
		s.finishWorkbench(ctx, task, "failed", "authenticate", "executor_start_failed", true)
		return
	}
	done := make(chan error, 1)
	s.trackRunner(func() { done <- command.Wait() })
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-done:
			s.finishWorkbench(ctx, task, "needs_review", "authenticate", "activation_executor_interrupted", false)
			_ = s.syncWorkbenchAccounts(ctx)
			return
		case <-ticker.C:
			var receipt pipelineReceipt
			if readRegisterJSON(filepath.Join(s.registerFolder(executor), "result.json"), &receipt) == nil {
				_ = s.workbenchCall(ctx, map[string]any{"operation": "progress", "id": task.ID, "attempt": task.Attempt, "stage": receipt.Stage, "reason": receipt.Reason}, nil)
			}
		}
	}
}

func (s *Server) executeWorkbenchFamily(ctx context.Context, task workbenchTask) {
	var member struct {
		Role      string `json:"role"`
		Region    string `json:"region"`
		Organizer string `json:"organizer"`
	}
	if s.workbenchCall(ctx, map[string]any{"operation": "family_task", "id": task.ID}, &member) != nil || member.Role == "" {
		s.finishWorkbench(ctx, task, "needs_review", "family", "family_binding_invalid", false)
		return
	}
	account := s.lookup(task.Account)
	if account == nil || (member.Region != "CN" && member.Region != "US") {
		s.finishWorkbench(ctx, task, "waiting", "family", "account_region_requires_verification", false)
		return
	}
	input := handoffInput{Email: account.AppleID, Password: s.workbenchPassword(ctx, account.ID), Family: registrationFamily{
		Role: member.Role, Region: member.Region, AcceptSubscription: member.Role == "organizer"}}
	if member.Role == "member" {
		input.Family.Organizer = member.Organizer
	}
	if err := s.reconcileWorkbenchFamily(ctx, task, account, input); err != nil {
		s.finishWorkbench(ctx, task, "needs_review", "family-reconcile", err.Error(), false)
		return
	}
	if member.Role == "member" && !s.readyFamilyOrganizer(member.Organizer) {
		s.finishWorkbench(ctx, task, "waiting", "family", "family_organizer_not_ready", false)
		return
	}
	if member.Role == "organizer" {
		plan := s.registrationFamilyAction(ctx, account, input, "subscription-plan", "")
		if plan["ok"] != true {
			s.finishWorkbench(ctx, task, "needs_review", "subscription", "subscription_readback_required", false)
			return
		}
		if member.Region == "US" {
			if err := s.ensureWorkbenchUSSubscription(ctx, task, account, plan["existing"] == true); err != nil {
				state := "needs_review"
				switch err.Error() {
				case "billing_source_unavailable", "billing_source_invalid", "billing_source_busy", "billing_source_limited", "subscription_balance_unconfirmed", "gift_pool_empty", "subscription_billing_required", "subscription_auth_required", "subscription_disabled", "subscription_balance_insufficient", "family_account_not_activated", "family_preflight_required", "family_not_eligible", "family_existing_membership":
					state = "waiting"
				}
				s.finishWorkbench(ctx, task, state, "subscription", err.Error(), false)
				return
			}
		} else if plan["existing"] != true {
			reason := "subscription_payment_required"
			if member.Region == "US" {
				reason = "us_gift_card_and_subscription_verification_required"
			}
			s.finishWorkbench(ctx, task, "waiting", "subscription", reason, false)
			return
		}
	}
	steps := []string{"family-join", "family-join-storage", "family-verify"}
	if member.Role == "organizer" {
		steps = []string{"family-create", "family-share", "family-verify"}
	}
	for _, step := range steps {
		_ = s.workbenchCall(ctx, map[string]any{"operation": "progress", "id": task.ID, "attempt": task.Attempt, "stage": step}, nil)
		var prior struct {
			Existing bool `json:"existing"`
		}
		if step != "family-verify" {
			if s.workbenchCall(ctx, map[string]any{"operation": "begin_operation", "id": task.ID, "step": step}, &prior) != nil {
				s.finishWorkbench(ctx, task, "needs_review", step, "family_readback_required", false)
				return
			}
			if prior.Existing {
				continue
			}
		}
		result := s.registrationFamilyAction(ctx, account, input, step, "")
		if result["ok"] != true {
			reason, _ := result["reason"].(string)
			s.finishWorkbench(ctx, task, "needs_review", step, reason, false)
			return
		}
		if step != "family-verify" {
			if s.workbenchCall(ctx, map[string]any{"operation": "finish_operation", "id": task.ID, "step": step, "result": map[string]bool{"ok": true}}, nil) != nil {
				s.finishWorkbench(ctx, task, "needs_review", step, "family_receipt_save_failed", false)
				return
			}
		}
	}
	live := s.workbenchFamilyRead(ctx, account)
	cacheSafeActionResult(account, &live)
	quota := s.workbenchStorageRead(ctx, account)
	cacheSafeActionResult(account, &quota)
	if !live.OK || !sharedFamilyReady(live.Family) || !quota.OK || quota.Storage == nil || quota.Storage.TotalBytes < registrationPlanBytes {
		s.finishWorkbench(ctx, task, "needs_review", "family-verify", "family_readback_required", false)
		return
	}
	s.finishWorkbench(ctx, task, "succeeded", "family-verify", "family_confirmed", false)
	// A ready organizer unblocks only the members already bound to this group.
	if member.Role == "organizer" {
		_ = s.workbenchCall(ctx, map[string]any{"operation": "family_wake_members", "id": task.ID}, nil)
	}
}
