package dashboard

import (
	"context"
	"encoding/json"
	"github.com/Laky-64/appleservices/internal/accountguard"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/internal/control"
)

type mailBridgeAccount struct {
	FamilyRole string `json:"family_role,omitempty"`
	ID         string `json:"id"`
	AppleID    string `json:"apple_id"`
	Ready      bool   `json:"ready"`
	Reason     string `json:"reason,omitempty"`
}

func (s *Server) mailBridgeReady(account *Account) bool {
	ready, _ := s.mailBridgeStatus(account)
	return ready
}

func (s *Server) mailBridgeStatus(account *Account) (bool, string) {
	if account == nil {
		return false, "account_missing"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if !s.mailBridgeAuthorizations(ctx)[account.ID] {
		return false, "manual_import_required"
	}
	return s.mailBridgeExportEligibility(account, true)
}

func (s *Server) mailBridgeAuthorizations(ctx context.Context) map[string]bool {
	allowed := map[string]bool{}
	var rows []struct {
		Account      string  `json:"account_id"`
		State        string  `json:"state"`
		AuthorizedAt float64 `json:"authorized_at"`
	}
	if s.workbenchCall(ctx, map[string]any{"operation": "handoffs"}, &rows) != nil {
		return allowed
	}
	for _, row := range rows {
		if row.AuthorizedAt > 0 && (row.State == "pending" || row.State == "needs_review") {
			allowed[row.Account] = true
		}
	}
	return allowed
}

func (s *Server) mailBridgeEligible(account *Account) bool {
	ready, _ := s.mailBridgeEligibility(account)
	return ready
}

func (s *Server) mailBridgeEligibility(account *Account) (bool, string) {
	return s.mailBridgeExportEligibility(account, false)
}

func (s *Server) mailBridgeExportEligibility(account *Account, manual bool) (bool, string) {
	if account == nil {
		return false, "account_missing"
	}
	if accountguard.Check(account.Dir) != nil {
		return false, "account_protected"
	}
	if s.registrationInProgress(account) || !acceptedCheckpointReady(account.Dir, account.AppleID) {
		return false, "checkpoint_unavailable"
	}
	if manual {
		return s.manualBridgeEligibility(account)
	}
	status := s.accountStatus(account)
	if !status.Running {
		return false, "worker_stopped"
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	var live control.View
	if s.callFor(ctx, account.Dir, "/view", nil, &live) != nil {
		return false, "worker_control_unavailable"
	}
	if !slices.Contains(live.Capabilities, "mail-bridge-credentials") || !slices.Contains(live.Capabilities, "health-v2") {
		return false, "worker_upgrade_required"
	}
	var liveStatus Status
	if json.Unmarshal(live.Status, &liveStatus) != nil || liveStatus.PID != status.PID || !liveStatus.Running {
		return false, "session_unverified"
	}
	// Manual import hands subsequent login to 8788. Its existing device-code
	// adapter explicitly supports local codes independently of old GSA freshness.
	if !normalizeHealth(account.Dir, liveStatus).SessionVerified && !(manual && live.CodeReady && slices.Contains(live.Capabilities, control.LocalCodeCapability)) {
		return false, "session_unverified"
	}
	if !live.BridgeCredentialsReady {
		return false, "credentials_unavailable"
	}
	family, _, stale := readFamilyCache(account)
	if family == nil || stale || !sharedFamilyReady(family) {
		return false, "family_unverified_or_stale"
	}
	storage, stale := readStorageCache(account, storageCacheFile)
	if storage == nil || stale || storage.Storage == nil || storage.Storage.TotalBytes < registrationPlanBytes {
		return false, "storage_unverified_or_stale"
	}
	return true, ""
}

func (s *Server) serveMailBridgeAccounts(w http.ResponseWriter, r *http.Request) {
	_ = json.NewEncoder(w).Encode(map[string]any{"accounts": s.bridgeAccounts(r.Context())})
}

func (s *Server) bridgeAccounts(ctx context.Context) []mailBridgeAccount {
	s.accountsMu.Lock()
	accounts := append([]*Account(nil), s.accounts...)
	s.accountsMu.Unlock()
	items := make([]mailBridgeAccount, 0, len(accounts))
	allowed := s.mailBridgeAuthorizations(ctx)
	for _, account := range accounts {
		if strings.TrimSpace(account.AppleID) == "" {
			continue
		}
		ready, reason := false, "manual_import_required"
		if allowed[account.ID] {
			ready, reason = s.mailBridgeExportEligibility(account, true)
		}
		role := ""
		if family, _, _ := readFamilyCache(account); family != nil && family.Member {
			role = "member"
			if family.Organizer {
				role = "organizer"
			}
		}
		items = append(items, mailBridgeAccount{ID: account.ID, AppleID: account.AppleID, Ready: ready, Reason: reason, FamilyRole: role})
	}
	return items
}

func (s *Server) serveMailBridgeCredentials(w http.ResponseWriter, r *http.Request) {
	account := s.lookup(r.URL.Query().Get("account"))
	if r.URL.Query().Get("account") == "" || !s.mailBridgeReady(account) {
		http.Error(w, `{"message":"bridge account not ready"}`, http.StatusConflict)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	credentials, ok := s.bridgeCredentials(ctx, account)
	if !ok {
		http.Error(w, `{"message":"bridge credentials unavailable"}`, http.StatusConflict)
		return
	}
	_ = json.NewEncoder(w).Encode(credentials)
}

func (s *Server) bridgeCredentials(ctx context.Context, account *Account) (control.BridgeCredentials, bool) {
	var credentials control.BridgeCredentials
	if account == nil || !s.mailBridgeReady(account) {
		return credentials, false
	}
	credentials.AppleID, credentials.Password = account.AppleID, s.workbenchPassword(ctx, account.ID)
	if credentials.Password == "" {
		_ = s.callFor(ctx, account.Dir, "/bridge-credentials", struct{}{}, &credentials)
	}
	if credentials.Password == "" || !strings.EqualFold(strings.TrimSpace(credentials.AppleID), strings.TrimSpace(account.AppleID)) || !s.mailBridgeReady(account) {
		return control.BridgeCredentials{}, false
	}
	return credentials, true
}

func (s *Server) manualBridgeEligibility(account *Account) (bool, string) {
	// Historical membership survives cache age; 8788 owns login and renewal.
	family, _, _ := readFamilyCache(account)
	if !sharedFamilyReady(family) {
		return false, "family_unconfirmed"
	}
	if _, err := os.Stat(filepath.Join(s.workbenchRoot(), "workbench.sqlite3")); err == nil {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var entitlement struct {
			Expired bool `json:"expired"`
		}
		if s.workbenchCall(ctx, map[string]any{"operation": "bridge_entitlement", "id": account.ID}, &entitlement) != nil {
			return false, "workbench_storage_unavailable"
		}
		if entitlement.Expired {
			return false, "subscription_expired"
		}
	}
	if !s.accountStatus(account).Running {
		if _, err := s.storedCodeConfig(account); err != nil {
			return false, "code_provider_unavailable"
		}
	} else {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		var live control.View
		if s.callFor(ctx, account.Dir, "/view", nil, &live) != nil || !live.CodeReady || !slices.Contains(live.Capabilities, control.LocalCodeCapability) {
			return false, "code_provider_unavailable"
		}
	}
	return true, ""
}
