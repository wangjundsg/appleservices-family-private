package dashboard

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/icloud"
	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
)

func forwardTarget(info *icloud.HideMyEmailInfo, target string) bool {
	return info != nil && strings.EqualFold(strings.TrimSpace(info.SelectedForward), target)
}

func forwardCandidate(info *icloud.HideMyEmailInfo, target string) bool {
	if info == nil {
		return false
	}
	for _, email := range info.ForwardToEmails {
		if strings.EqualFold(strings.TrimSpace(email), target) {
			return true
		}
	}
	return forwardTarget(info, target)
}

func (s *Server) forwardingBusy(ctx context.Context, account string) bool {
	if _, err := os.Stat(filepath.Join(s.workbenchRoot(), "workbench.sqlite3")); os.IsNotExist(err) {
		return false
	}
	var result struct {
		Busy bool `json:"busy"`
	}
	return s.workbenchCall(ctx, map[string]any{"operation": "forward_busy", "account": account}, &result) != nil || result.Busy
}

func (s *Server) forwardingWorkerIdle(account *Account) bool {
	if !s.launchMu.TryLock() {
		return false
	}
	defer s.launchMu.Unlock()
	// An online device worker owns OTP generation, not the HME web client.
	return !s.registrationInProgress(account)
}

func (s *Server) executeWorkbenchForward(parent context.Context, task workbenchTask) {
	ctx, cancel := context.WithTimeout(parent, 8*time.Minute)
	defer cancel()
	stage := "forward-preflight"
	finish := func(state, reason string) {
		if reason == "forward_superseded" {
			state = "stopped"
		}
		if state == "failed" {
			if waiting := forwardWaitingReason(reason); waiting != "" {
				state, reason = "waiting", waiting
			}
		}
		s.finishWorkbench(context.WithoutCancel(parent), task, state, stage, reason, state == "failed")
	}
	account := s.lookup(task.Account)
	if account == nil {
		finish("failed", "account_not_found")
		return
	}
	unlock, err := lockWorkbenchScheduler(filepath.Join(s.config.Dir, ".workbench-runner.lock"))
	if err != nil {
		finish("failed", "forward_executor_busy")
		return
	}
	defer unlock()
	if !s.forwardingWorkerIdle(account) {
		finish("failed", "forward_account_worker_busy")
		return
	}
	action := s.forwardingActions(ctx, account)
	call := func(operation string, values map[string]any, result any) error {
		if values == nil {
			values = map[string]any{}
		}
		values["operation"], values["id"] = operation, task.ID
		values["attempt"] = task.Attempt
		return s.workbenchCall(ctx, values, result)
	}
	progress := func(next string) { stage = next; s.commerceProgress(ctx, task, next) }
	live, readErr := action("hme-list", "")
	previous := ""
	aliases := []string{account.AppleID}
	if live.HideMyEmail != nil {
		previous = live.HideMyEmail.SelectedForward
		for _, alias := range live.HideMyEmail.Aliases {
			aliases = append(aliases, alias.Email)
		}
	}
	if readErr != nil && forwardWaitingReason(readErr.Error()) == "" {
		finish("failed", readErr.Error())
		return
	}
	var binding struct {
		Address  string `json:"address"`
		Provider string `json:"provider"`
	}
	if err = call("forward_reserve", map[string]any{"aliases": aliases, "observed": previous}, &binding); err != nil {
		finish("failed", err.Error())
		return
	}
	if readErr != nil {
		finish("failed", readErr.Error())
		return
	}
	if live.HideMyEmail == nil {
		finish("failed", "forward_hme_read_required")
		return
	}
	if err = call("forward_expected", map[string]any{"observed": previous}, nil); err != nil {
		finish("failed", err.Error())
		return
	}
	progress("forward-provision")
	if err = call("forward_provision", map[string]any{"aliases": aliases}, nil); err != nil {
		if forwardWaitingReason(err.Error()) != "" {
			finish("failed", err.Error())
		} else {
			finish("needs_review", err.Error())
		}
		return
	}
	// Admission and source changes must be coordinated with the current readers.
	if forwarding, ok := task.Snapshot["forwarding"].(map[string]any); ok && forwarding["expected"] != nil {
		fresh, e := action("hme-list", "")
		if e != nil || fresh.HideMyEmail == nil {
			finish("failed", "forward_hme_read_required")
			return
		}
		previous = fresh.HideMyEmail.SelectedForward
		live = fresh
	}
	if err = call("forward_receipt_prepare", map[string]any{"aliases": aliases, "previous": previous}, nil); err != nil {
		finish("failed", err.Error())
		return
	}
	observed := func(step string) error { return call("forward_observed", map[string]any{"step": step}, nil) }
	intent := func(step string) (bool, error) {
		var prior struct {
			Existing bool `json:"existing"`
		}
		err := call("forward_intent", map[string]any{"step": step, "since": time.Now().UTC().Format(time.RFC3339Nano)}, &prior)
		return prior.Existing, err
	}
	if !forwardTarget(live.HideMyEmail, binding.Address) && !forwardCandidate(live.HideMyEmail, binding.Address) {
		progress("forward-send")
		prior, e := intent("forward-send")
		if e != nil {
			finish("needs_review", e.Error())
			return
		}
		if !prior {
			live, e = action("hme-reachable-start", binding.Address)
			if e != nil || live.Stage != "hme-reachable-code" {
				finish("needs_review", "forward_contact_send_requires_readback")
				return
			}
			if e = observed("forward-send"); e != nil {
				finish("needs_review", e.Error())
				return
			}
		}
		progress("forward-code")
		var receipt struct {
			OK   bool   `json:"ok"`
			Code string `json:"code"`
		}
		deadline := time.Now().Add(2 * time.Minute)
		for time.Now().Before(deadline) {
			if err = call("forward_code", nil, &receipt); err != nil {
				finish("failed", err.Error())
				return
			}
			if receipt.OK {
				break
			}
			select {
			case <-ctx.Done():
				finish("needs_review", "forward_cancelled")
				return
			case <-time.After(3 * time.Second):
			}
		}
		if !receipt.OK {
			finish("failed", "forward_code_timeout")
			return
		}
		progress("forward-verify")
		prior, e = intent("forward-verify")
		if e != nil || prior {
			finish("needs_review", "forward_verification_requires_readback")
			return
		}
		live, e = action("hme-reachable-verify", receipt.Code)
		receipt.Code = ""
		if e != nil {
			live, _ = action("hme-list", "")
		}
		if !forwardCandidate(live.HideMyEmail, binding.Address) {
			finish("needs_review", "forward_contact_verification_unconfirmed")
			return
		}
		if e = observed("forward-verify"); e != nil {
			finish("needs_review", e.Error())
			return
		}
	}
	if !forwardTarget(live.HideMyEmail, binding.Address) {
		progress("forward-switch")
		prior, e := intent("forward-switch")
		if e != nil || prior {
			finish("needs_review", "forward_switch_requires_readback")
			return
		}
		live, _ = action("hme-forward", binding.Address)
		if !forwardTarget(live.HideMyEmail, binding.Address) {
			live, _ = action("hme-list", "")
		}
		if !forwardTarget(live.HideMyEmail, binding.Address) {
			finish("needs_review", "forward_switch_unconfirmed")
			return
		}
		if e = observed("forward-switch"); e != nil {
			finish("needs_review", e.Error())
			return
		}
	}
	progress("forward-readback")
	live, err = action("hme-list", "")
	if err != nil || !forwardTarget(live.HideMyEmail, binding.Address) {
		finish("needs_review", "forward_readback_mismatch")
		return
	}
	if err = call("forward_confirm", map[string]any{"observed": live.HideMyEmail.SelectedForward, "previous": previous}, nil); err != nil {
		finish("needs_review", err.Error())
		return
	}
	if err = call("forward_receipt_commit", nil, nil); err != nil {
		finish("needs_review", err.Error())
		return
	}
	finish("succeeded", "forward_apple_confirmed_mail_flow_unverified")
}

// These are the same HME/account clients used by the device controller. Keeping
// them in this task avoids starting an activation-capable worker just to forward mail.
func (s *Server) forwardingActions(ctx context.Context, account *Account) func(string, string) (control.Result, error) {
	var hme *icloud.HideMyEmailClient
	var portal *icloud.AppleAccountClient
	codeFailure := ""
	password := s.workbenchPassword(ctx, account.ID)
	codeProvider := func(child context.Context) (string, error) {
		result := s.accountCode(child, account, account.Dir)
		if !result.OK || result.Code == "" {
			codeFailure = "forward_" + result.Stage
			return "", errors.New("forward_local_verification_unavailable")
		}
		return result.Code, nil
	}
	return func(name, value string) (control.Result, error) {
		var result control.Result
		if err := accountguard.Check(account.Dir); err != nil {
			return result, errors.New("account_protected")
		}
		if !acceptedCheckpointReady(account.Dir, account.AppleID) {
			return result, errors.New("account_not_activated")
		}
		child, cancel := context.WithTimeout(ctx, 115*time.Second)
		defer cancel()
		var err error
		if hme == nil {
			hme, err = icloud.NewHideMyEmailClient(account.Dir, account.AppleID)
			if err != nil {
				return result, err
			}
		}
		info, err := hme.List(child)
		if errors.Is(err, icloud.ErrHMEAuthenticationRequired) {
			if err = hme.AuthenticateAndAcceptTerms(child, password, codeProvider); err == nil {
				info, err = hme.List(child)
			}
		}
		if err != nil {
			if codeFailure != "" {
				return result, errors.New(codeFailure)
			}
			for message, category := range map[string]string{
				"Apple web authentication could not be initialized":             "forward_hme_auth_init_failed",
				"Apple web account federation failed":                           "forward_hme_federation_failed",
				"Apple web SRP challenge failed":                                "forward_hme_srp_challenge_failed",
				"Apple rejected the trusted-device verification code":           "forward_local_code_rejected",
				"local trusted-device code generation failed":                   "forward_local_code_failed",
				"Apple web credentials were rejected":                           "forward_hme_credentials_rejected",
				"Apple web session trust failed":                                "forward_hme_trust_failed",
				"Apple iCloud Web session establishment failed":                 "forward_hme_setup_failed",
				"iCloud+ Hide My Email is unavailable for this account":         "forward_hme_unavailable",
				"Apple trusted-device code request failed":                      "forward_hme_challenge_request_failed",
				"hide my email web login requires the current account password": "account_password_required",
			} {
				if err.Error() == message {
					return result, errors.New(category)
				}
			}
			return result, errors.New("forward_hme_authentication_required")
		}
		result.HideMyEmail = info
		switch name {
		case "hme-list":
			result.OK = true
		case "hme-reachable-start":
			portal, err = icloud.NewAppleAccountClientWithStore(account.Dir, account.AppleID)
			if err != nil {
				return result, errors.New("forward_account_session_unavailable")
			}
			if err = portal.Resume(child); err != nil {
				err = portal.Authenticate(child, password, codeProvider)
			}
			if err != nil {
				return result, errors.New("forward_account_authentication_required")
			}
			if err = portal.BeginReachableEmail(child, value, password); err != nil {
				return result, errors.New("forward_contact_send_requires_readback")
			}
			result.OK, result.Stage = true, "hme-reachable-code"
		case "hme-reachable-verify":
			if portal == nil {
				portal, err = icloud.NewAppleAccountClientWithStore(account.Dir, account.AppleID)
				if err != nil || portal.Resume(child) != nil {
					return result, errors.New("forward_account_authentication_required")
				}
			}
			target := portal.PendingReachableEmail()
			if target == "" {
				return result, errors.New("forward_challenge_missing")
			}
			verifyErr := portal.VerifyReachableEmail(child, value)
			for attempt := 0; attempt < 8; attempt++ {
				info, err = hme.List(child)
				if err == nil && forwardCandidate(info, target) {
					result.OK, result.HideMyEmail = true, info
					return result, nil
				}
				if verifyErr != nil {
					break
				}
				select {
				case <-child.Done():
					return result, child.Err()
				case <-time.After(time.Second):
				}
			}
			return result, errors.New("forward_contact_verification_unconfirmed")
		case "hme-forward":
			if !forwardCandidate(info, value) {
				return result, errors.New("forward_candidate_missing")
			}
			if err = hme.UpdateForwardTo(child, value); err != nil {
				return result, errors.New("forward_switch_requires_readback")
			}
			result.HideMyEmail, err = hme.List(child)
			result.OK = err == nil && forwardTarget(result.HideMyEmail, value)
		default:
			return result, errors.New("forward_action_invalid")
		}
		if !result.OK {
			return result, errors.New("forward_readback_mismatch")
		}
		return result, nil
	}
}
