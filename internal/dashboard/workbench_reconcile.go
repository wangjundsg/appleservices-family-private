package dashboard

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"

	"github.com/Laky-64/appleservices/icloud"
)

// Reconciliation only observes. An unknown operation never reaches its writer.
func (s *Server) reconcileWorkbenchFamily(ctx context.Context, task workbenchTask, account *Account, input handoffInput) error {
	var pending []struct {
		Step string `json:"step"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "pending_operations", "id": task.ID}, &pending); err != nil {
		return err
	}
	for _, operation := range pending {
		switch operation.Step {
		case "gift-redeem":
			result := savedGiftReceipt(filepath.Join(account.Dir, "workbench-commerce", task.ID))
			if result == nil {
				return errors.New("gift_redemption_requires_readback")
			}
			if err := s.workbenchCall(ctx, map[string]any{"operation": "gift_result", "id": task.ID, "state": "redeemed", "credit": result["credit_minor"], "balance": result["balance_minor"]}, nil); err != nil {
				return err
			}
		case "subscription-buy", "subscription-cancel":
			rows, err := s.runWorkbenchCommerce(ctx, task, account, "reconcile", "-account-balance-only")
			receipt := commerceReceipt(rows, "subscription-readback")
			data, _ := json.Marshal(receipt["subscription"])
			var subscription icloud.SkillSubscriptionInfo
			paid, _ := receipt["paid_bytes"].(float64)
			if err != nil || json.Unmarshal(data, &subscription) != nil || !subscription.Present || !subscription.MatchesTarget(icloud.PurchaseTarget{Bytes: registrationPlanBytes, PriceMinor: 99, Currency: "USD", Period: "month"}) || paid < float64(registrationPlanBytes) {
				return errors.New("subscription_readback_required")
			}
			if operation.Step == "subscription-cancel" {
				if subscription.AutoRenew {
					return errors.New("subscription_renewal_unconfirmed")
				}
				if err := s.workbenchCall(ctx, map[string]any{"operation": "commerce_update", "id": task.ID, "state": "ready", "paidBytes": uint64(paid), "autoRenew": false, "expiresAt": subscription.ExpiresAt}, nil); err != nil {
					return err
				}
			}
		case "family-create", "family-share", "family-join", "family-join-storage":
			result := s.workbenchFamilyRead(ctx, account)
			if !result.OK || result.Family == nil {
				return errors.New("family_readback_required")
			}
			f := result.Family
			if operation.Step == "family-create" {
				if !f.Member || !f.Organizer {
					return errors.New("family_readback_required")
				}
			} else if operation.Step == "family-join" {
				organizer := s.lookup(input.Family.Organizer)
				if organizer == nil || !f.Member || f.Organizer {
					return errors.New("family_readback_required")
				}
				cmd := exec.CommandContext(ctx, filepath.Join(filepath.Dir(s.config.Worker), "familyinspect.exe"), "-dir", organizer.Dir, "-verify-pool-member-dir", account.Dir, "-safe-json")
				cmd.Dir = s.config.RepoRoot
				cmd.Env = filteredActivationEnv(organizer.AppleID)
				configureProcess(cmd)
				if cmd.Run() != nil {
					return errors.New("family_readback_required")
				}
			} else if !sharedFamilyReady(f) || f.Organizer != (input.Family.Role == "organizer") {
				return errors.New("family_readback_required")
			}
		default:
			return errors.New("operation_requires_readback")
		}
		if err := s.commerceDone(ctx, task, operation.Step); err != nil {
			return err
		}
	}
	return nil
}

func savedGiftReceipt(folder string) map[string]any {
	files, _ := filepath.Glob(filepath.Join(folder, "redeem-*.jsonl"))
	for _, filename := range files {
		f, err := os.Open(filename)
		if err != nil {
			continue
		}
		scanner := bufio.NewScanner(f)
		scanner.Buffer(make([]byte, 4096), 2<<20)
		var result map[string]any
		for scanner.Scan() {
			var row map[string]any
			if json.Unmarshal(scanner.Bytes(), &row) == nil && row["stage"] == "gift-card-returned" && row["verified"] == true {
				candidate, _ := row["result"].(map[string]any)
				if candidate["state"] == "credited" {
					result = candidate
				}
			}
		}
		scanErr := scanner.Err()
		f.Close()
		if scanErr == nil && result != nil {
			return result
		}
	}
	return nil
}
