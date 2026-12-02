package dashboard

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"time"

	"github.com/Laky-64/appleservices/internal/privatefs"
)

// Journals and card files live under the existing account asset boundary.
func (s *Server) runWorkbenchCommerce(ctx context.Context, task workbenchTask, account *Account, step string, args ...string) ([]map[string]any, error) {
	rows, err := s.runWorkbenchCommerceOnce(ctx, task, account, step, args...)
	// Only read-only balance/status calls may refresh a rejected Store session.
	if err != nil && ctx.Err() == nil && len(args) == 1 && args[0] == "-account-balance-only" {
		path := filepath.Join(account.Dir, "workbench-commerce", task.ID, "store-session.private.json")
		if os.Rename(path, path+".failed-"+fmt.Sprint(time.Now().UnixNano())) == nil {
			return s.runWorkbenchCommerceOnce(ctx, task, account, step, args...)
		}
	}
	return rows, err
}

func (s *Server) runWorkbenchCommerceOnce(ctx context.Context, task workbenchTask, account *Account, step string, args ...string) ([]map[string]any, error) {
	folder := filepath.Join(account.Dir, "workbench-commerce", task.ID)
	if err := privatefs.EnsureDir(folder); err != nil {
		return nil, err
	}
	journal := filepath.Join(folder, step+"-"+fmt.Sprint(time.Now().UnixNano())+".jsonl")
	base := []string{"-dir", account.Dir, "-accepted", filepath.Join(account.Dir, "icloud-accepted.json"), "-journal", journal, "-claude-skill", "-native-store"}
	if step == "buy" {
		var billing map[string]any
		if err := s.workbenchCall(ctx, map[string]any{"operation": "billing_bind", "id": task.ID}, &billing); err != nil {
			return nil, err
		}
		if billing != nil {
			if billing["accountId"] != account.ID {
				return nil, errors.New("billing_binding_invalid")
			}
			billing["appleId"] = account.AppleID
			data, err := json.Marshal(billing)
			if err != nil {
				return nil, err
			}
			file := filepath.Join(folder, "billing-profile.private.json")
			if err := os.WriteFile(file, data, 0600); err != nil {
				return nil, err
			}
			defer os.Remove(file)
			base = append(base, "-billing-profile-file", file)
		}
	}
	storeSession := filepath.Join(folder, "store-session.private.json")
	if _, err := os.Stat(storeSession); err == nil {
		base = append(base, "-store-session-in", storeSession)
	} else if os.IsNotExist(err) {
		base = append(base, "-local-store-code", "-store-session-out", storeSession)
	} else {
		return nil, errors.New("subscription_session_unavailable")
	}
	child, cancel := context.WithTimeout(ctx, 4*time.Minute)
	defer cancel()
	command := exec.CommandContext(child, filepath.Join(filepath.Dir(s.config.Worker), "icloudpurchase.exe"), append(base, args...)...)
	command.Dir = s.config.RepoRoot
	command.Env = append(filteredActivationEnv(account.AppleID), "APPLESERVICES_PASSWORD="+s.workbenchPassword(ctx, account.ID))
	configureProcess(command)
	// Raw protocol output never enters dashboard responses or general logs.
	log, err := os.OpenFile(journal+".log", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return nil, err
	}
	defer log.Close()
	command.Stdout, command.Stderr = log, log
	runErr := command.Run()
	f, err := os.Open(journal)
	if err != nil {
		return nil, errors.New("subscription_auth_required")
	}
	defer f.Close()
	var rows []map[string]any
	scan := bufio.NewScanner(f)
	scan.Buffer(make([]byte, 4096), 2<<20)
	for scan.Scan() {
		var row map[string]any
		if json.Unmarshal(scan.Bytes(), &row) != nil {
			return nil, errors.New("subscription_readback_required")
		}
		rows = append(rows, row)
	}
	if scan.Err() != nil {
		return nil, errors.New("subscription_readback_required")
	}
	return rows, runErr
}

func commerceReceipt(rows []map[string]any, stage string) map[string]any {
	for i := len(rows) - 1; i >= 0; i-- {
		if rows[i]["stage"] == stage {
			return rows[i]
		}
	}
	return nil
}

func commerceFailure(rows []map[string]any) string {
	if receipt := commerceReceipt(rows, "store-authentication"); receipt["store-ready"] == true {
		return "subscription_balance_unconfirmed"
	}
	return "subscription_auth_required"
}

func (s *Server) commerceProgress(ctx context.Context, task workbenchTask, step string) {
	_ = s.workbenchCall(ctx, map[string]any{"operation": "progress", "id": task.ID, "attempt": task.Attempt, "stage": step}, nil)
}

func (s *Server) commerceIntent(ctx context.Context, task workbenchTask, step string) (bool, error) {
	var prior struct {
		Existing bool `json:"existing"`
	}
	err := s.workbenchCall(ctx, map[string]any{"operation": "begin_operation", "id": task.ID, "step": step}, &prior)
	return prior.Existing, err
}

func (s *Server) commerceDone(ctx context.Context, task workbenchTask, step string) error {
	return s.workbenchCall(ctx, map[string]any{"operation": "finish_operation", "id": task.ID, "step": step, "result": map[string]bool{"ok": true}}, nil)
}

// Check every member before spending on the organizer; never alter an existing family.
func (s *Server) preflightWorkbenchFamily(ctx context.Context, task workbenchTask) error {
	var families []struct {
		Members []struct {
			ID   string `json:"account_id"`
			Task string `json:"task_id"`
			Role string `json:"role"`
		} `json:"members"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "families"}, &families); err != nil {
		return err
	}
	for _, family := range families {
		found := false
		for _, m := range family.Members {
			if m.Task == task.ID {
				found = true
			}
		}
		if !found {
			continue
		}
		if len(family.Members) != 6 {
			return errors.New("family_incomplete")
		}
		for _, m := range family.Members {
			a := s.lookup(m.ID)
			if a == nil || !acceptedCheckpointReady(a.Dir, a.AppleID) {
				return errors.New("family_account_not_activated")
			}
			live := s.workbenchFamilyRead(ctx, a)
			if !live.OK || live.Family == nil {
				return errors.New("family_preflight_required")
			}
			f := live.Family
			if f.Member {
				if m.Role != "organizer" || !f.Organizer || f.Members != 1 || f.Pending != 0 || f.Invitations != 0 {
					return errors.New("family_existing_membership")
				}
			} else if !f.EligibilityKnown || !f.Eligible {
				return errors.New("family_not_eligible")
			}
		}
		return nil
	}
	return errors.New("family_binding_invalid")
}

// Each money-changing step has its own durable intent, receipt and exact binding.
func (s *Server) ensureWorkbenchUSSubscription(ctx context.Context, task workbenchTask, account *Account, existing bool) error {
	if !existing {
		if !s.config.AllowSubscription {
			return errors.New("subscription_disabled")
		}
		if err := s.preflightWorkbenchFamily(ctx, task); err != nil {
			return err
		}
		s.commerceProgress(ctx, task, "subscription-balance")
		rows, err := s.runWorkbenchCommerce(ctx, task, account, "balance", "-account-balance-only")
		entry := commerceReceipt(rows, "account-credit")
		if err != nil || entry == nil {
			return errors.New(commerceFailure(rows))
		}
		check, _ := entry["check"].(map[string]any)
		balance, known := check["balance_minor"].(float64)
		known = known && check["balance_known"] == true
		if known {
			_ = s.workbenchCall(ctx, map[string]any{"operation": "commerce_update", "id": task.ID, "state": "balance_verified", "balance": int64(balance)}, nil)
		}
		// The family task authorizes one bound card. Unknown credit is not zero;
		// only the redemption receipt plus fresh balance can admit the purchase.
		if !known || balance < 99 {
			var card struct {
				Code  string `json:"code"`
				State string `json:"state"`
			}
			if err := s.workbenchCall(ctx, map[string]any{"operation": "gift_bind", "id": task.ID}, &card); err != nil {
				return err
			}
			if card.State == "redeemed" {
				if !known {
					return errors.New("subscription_balance_unconfirmed")
				}
				return errors.New("subscription_balance_insufficient")
			}
			if card.State != "bound" {
				return errors.New("gift_redemption_requires_readback")
			}
			folder := filepath.Join(account.Dir, "workbench-commerce", task.ID)
			if err := privatefs.EnsureDir(folder); err != nil {
				return err
			}
			file := filepath.Join(folder, "gift-code.private")
			if err := os.WriteFile(file, []byte(card.Code), 0600); err != nil {
				return errors.New("gift_storage_unavailable")
			}
			defer os.Remove(file)
			prior, err := s.commerceIntent(ctx, task, "gift-redeem")
			if err != nil || prior {
				return errors.New("gift_redemption_requires_readback")
			}
			s.commerceProgress(ctx, task, "gift-redeem")
			rows, _ = s.runWorkbenchCommerce(ctx, task, account, "redeem", "-gift-card-file", file, "-gift-card-country", "US", "-confirm-gift-card", "-confirm-us-50gb", "-redeem-only")
			receipt := commerceReceipt(rows, "gift-card-returned")
			result, _ := receipt["result"].(map[string]any)
			if receipt["verified"] != true || result["state"] != "credited" {
				_ = s.workbenchCall(ctx, map[string]any{"operation": "gift_result", "id": task.ID, "state": "needs_review", "reason": "gift_redemption_requires_readback"}, nil)
				return errors.New("gift_redemption_requires_readback")
			}
			if err := s.workbenchCall(ctx, map[string]any{"operation": "gift_result", "id": task.ID, "state": "redeemed", "credit": result["credit_minor"], "balance": result["balance_minor"]}, nil); err != nil {
				return err
			}
			if err := s.commerceDone(ctx, task, "gift-redeem"); err != nil {
				return err
			}
			balance, known = result["balance_minor"].(float64)
			if !known || balance < 99 {
				return errors.New("subscription_balance_insufficient")
			}
		}
		// Website generation must finish before a purchase intent is recorded.
		if err := s.workbenchCall(ctx, map[string]any{"operation": "billing_ensure", "id": task.ID}, nil); err != nil {
			return err
		}
		prior, err := s.commerceIntent(ctx, task, "subscription-buy")
		if err != nil {
			return errors.New("subscription_readback_required")
		}
		if !prior {
			s.commerceProgress(ctx, task, "subscription-buy")
			rows, _ = s.runWorkbenchCommerce(ctx, task, account, "buy", "-confirm-us-50gb", "-balance-funded-only")
			if commerceBillingRejected(rows) {
				if err := s.workbenchCall(ctx, map[string]any{"operation": "commerce_billing_rejected", "id": task.ID}, nil); err != nil {
					return err
				}
				return errors.New("subscription_billing_required")
			}
			if commerceReceipt(rows, "returned")["purchase-completed-and-quota-verified"] != true {
				return errors.New("subscription_readback_required")
			}
			if err := s.commerceDone(ctx, task, "subscription-buy"); err != nil {
				return err
			}
		}
	}
	// Read-before-cancel and final readback are in the existing native CLI.
	s.commerceProgress(ctx, task, "subscription-cancel")
	prior, err := s.commerceIntent(ctx, task, "subscription-cancel")
	if err != nil {
		return errors.New("subscription_renewal_unconfirmed")
	}
	if !prior {
		rows, _ := s.runWorkbenchCommerce(ctx, task, account, "cancel", "-cancel-auto-renew", "-confirm-us-50gb")
		receipt := commerceReceipt(rows, "renewal-disabled")
		if receipt == nil {
			return errors.New("subscription_renewal_unconfirmed")
		}
		credit, _ := commerceReceipt(rows, "account-credit")["check"].(map[string]any)
		if err := s.workbenchCall(ctx, map[string]any{"operation": "commerce_update", "id": task.ID, "state": "ready", "paidBytes": receipt["paid_bytes"], "autoRenew": false, "balance": credit["balance_minor"], "expiresAt": receipt["expires_at"]}, nil); err != nil {
			return err
		}
		if err := s.commerceDone(ctx, task, "subscription-cancel"); err != nil {
			return err
		}
	}
	return nil
}

func commerceBillingRejected(rows []map[string]any) bool {
	row := commerceReceipt(rows, "returned")
	sub, _ := row["subscription"].(map[string]any)
	return row["apple-code"] == "3017" && row["quota-read-success"] == true && row["paid-bytes"] == float64(0) && sub["present"] == false
}
