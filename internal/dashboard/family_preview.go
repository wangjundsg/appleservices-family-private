package dashboard

import (
	"context"
	"errors"
	"time"
)

type familyPreviewInput struct {
	Accounts  []string `json:"accounts"`
	Automatic bool     `json:"automatic"`
}

// Preview uses cached evidence and the existing reservation filter. The actual
// executor repeats Apple's eligibility checks before any family mutation.
func (s *Server) previewFamily(ctx context.Context, input familyPreviewInput) (map[string]any, error) {
	if len(input.Accounts) > 600 || (input.Automatic && len(input.Accounts) != 0) {
		return nil, errors.New("invalid_accounts")
	}
	var rows []struct {
		ID     string `json:"id"`
		Region string `json:"region"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "accounts"}, &rows); err != nil {
		return nil, err
	}
	regions := map[string]string{}
	for _, row := range rows {
		regions[row.ID] = row.Region
	}
	var unavailable map[string]string
	if err := s.workbenchCall(ctx, map[string]any{"operation": "family_preview_unavailable"}, &unavailable); err != nil {
		return nil, err
	}
	ids := input.Accounts
	if input.Automatic {
		var candidates []struct {
			ID string `json:"id"`
		}
		if err := s.workbenchCall(ctx, map[string]any{"operation": "family_auto_candidates"}, &candidates); err != nil {
			return nil, err
		}
		for _, row := range candidates {
			ids = append(ids, row.ID)
		}
	}
	items := []map[string]any{}
	seen := map[string]bool{}
	counts := map[string]int{}
	for _, id := range ids {
		account := s.lookup(id)
		if seen[id] || account == nil {
			return nil, errors.New("invalid_accounts")
		}
		seen[id] = true
		family, checked, stale := readFamilyCache(account)
		reason := "eligible"
		switch {
		case s.accountStatus(account).Protected:
			reason = "account_protected"
		case !acceptedCheckpointReady(account.Dir, account.AppleID):
			reason = "account_not_activated"
		case unavailable[id] != "":
			reason = unavailable[id]
		case regions[id] != "US" && regions[id] != "CN":
			reason = "account_region_requires_verification"
		case family == nil || stale:
			reason = "family_preflight_required"
		case family.Member || family.Organizer:
			reason = "family_existing_membership"
		case !family.EligibilityKnown || !family.Eligible:
			reason = "family_not_eligible"
		}
		if reason == "eligible" {
			counts[regions[id]]++
		}
		items = append(items, map[string]any{"id": id, "apple_id": account.AppleID, "region": regions[id], "eligible": reason == "eligible", "reason": reason, "checkedAt": checked})
	}
	return map[string]any{"items": items, "groupsByRegion": map[string]int{"US": counts["US"] / 6, "CN": counts["CN"] / 6},
		"batchSize": 6, "mutated": false, "requiresLivePreflight": true, "checkedAt": time.Now().UTC()}, nil
}
