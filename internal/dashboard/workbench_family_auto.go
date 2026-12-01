package dashboard

import (
	"context"
	"github.com/Laky-64/appleservices/internal/control"
	"time"
)

func familyCandidateReason(activated, online bool, live control.Result) string {
	if !activated {
		return "account_not_activated"
	}
	if !online {
		return "worker_unavailable"
	}
	if !live.OK || live.Family == nil {
		return "family_preflight_required"
	}
	f := live.Family
	if f.Member {
		return "family_existing_membership"
	}
	if !f.EligibilityKnown || !f.Eligible {
		return "family_not_eligible"
	}
	return "eligible"
}

// Only discovery runs here. Existing family tasks own all purchases and writes.
func (s *Server) executeWorkbenchFamilyAuto(ctx context.Context, task workbenchTask) {
	var candidates []struct {
		ID string `json:"id"`
	}
	if s.workbenchCall(ctx, map[string]any{"operation": "family_auto_candidates"}, &candidates) != nil {
		s.finishWorkbench(ctx, task, "failed", "family-check", "family_preflight_required", false)
		return
	}
	groups, _ := task.Snapshot["_familyAuto"].(float64)
	formed := 0
	for _, candidate := range candidates {
		if ctx.Err() != nil {
			return
		}
		account := s.lookup(candidate.ID)
		if account == nil {
			continue
		}
		s.commerceProgress(ctx, task, "family-check")
		status := s.accountStatus(account)
		activated := acceptedCheckpointReady(account.Dir, account.AppleID)
		online := status.Running && status.Authenticated
		var live control.Result
		if activated && online {
			child, cancel := context.WithTimeout(ctx, 45*time.Second)
			_ = s.callFor(child, account.Dir, "/action", control.Action{Action: "family-info"}, &live)
			cancel()
			cacheSafeActionResult(account, &live)
		}
		reason := familyCandidateReason(activated, online, live)
		if reason == "eligible" {
			child, cancel := context.WithTimeout(ctx, 45*time.Second)
			var plan control.Result
			_ = s.callFor(child, account.Dir, "/action", control.Action{Action: "storage-plan"}, &plan)
			cancel()
			if !plan.OK || registrationPlanAction(plan.StoragePlan) != "storage-skill-purchase-us" {
				reason = "account_region_requires_verification"
			}
		}
		if err := s.workbenchCall(ctx, map[string]any{"operation": "family_auto_record", "id": task.ID, "account": candidate.ID, "eligible": reason == "eligible", "reason": reason}, nil); err != nil {
			s.finishWorkbench(ctx, task, "needs_review", "family-check", "family_preflight_required", false)
			return
		}
		// Reserve each complete group immediately; older checks are never reused.
		var result struct {
			ID          string `json:"id"`
			Groups      int    `json:"groups"`
			TotalGroups int    `json:"totalGroups"`
		}
		if err := s.workbenchCall(ctx, map[string]any{"operation": "family_auto_finalize", "id": task.ID}, &result); err != nil {
			if err.Error() == "family_planner_stopped" {
				s.finishWorkbench(ctx, task, "stopped", "family-check", "stopped", false)
				return
			}
			s.finishWorkbench(ctx, task, "needs_review", "family-check", "family_preflight_required", false)
			return
		}
		formed = result.TotalGroups
		if formed >= int(groups) {
			break
		}
	}
	state, reason := "succeeded", "family_planning_complete"
	if formed < int(groups) {
		state, reason = "waiting", "family_candidates_insufficient"
	}
	s.finishWorkbench(ctx, task, state, "family-check", reason, false)
}
