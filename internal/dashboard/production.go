package dashboard

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
)

// ProductionAccount contains no password or device code. The host owns interface
// login, its once-only onboarding intent, forwarding and allocation policy.
type ProductionAccount struct {
	ID                   string    `json:"id"`
	AppleID              string    `json:"apple_id"`
	Region               string    `json:"region"`
	FamilyRole           string    `json:"family_role"`
	FamilyStale          bool      `json:"family_stale"`
	Entitlement          string    `json:"entitlement"`
	EntitlementSource    string    `json:"entitlement_source"`
	EntitlementCheckedAt time.Time `json:"entitlement_checked_at"`
	DefaultInterfaces    []string  `json:"default_interfaces"`
	Ready                bool      `json:"ready"`
	DeviceCodeReady      bool      `json:"device_code_ready"`
	Reason               string    `json:"reason,omitempty"`
	Phone                string    `json:"phone"`
	DeviceName           string    `json:"device_name"`
	RegistrationMethod   string    `json:"registration_method"`
	BrowserMode          string    `json:"browser_mode"`
	RegistrationProxy    string    `json:"registration_proxy"`
	RegistrationEgress   string    `json:"registration_egress"`
	ObservedExit         string    `json:"observed_exit"`
}

func (s *Server) productionAccount(account *Account) ProductionAccount {
	r := ProductionAccount{ID: account.ID, AppleID: account.AppleID, FamilyRole: "none", Entitlement: "unknown", DefaultInterfaces: []string{"icloud_web"}}
	family, _, stale := readFamilyCache(account)
	r.FamilyStale = stale || family == nil
	if family != nil {
		if family.Organizer {
			r.FamilyRole = "organizer"
			r.DefaultInterfaces = []string{"icloud_web", "apple_account"}
		} else if family.Member {
			r.FamilyRole = "member"
		}
	}
	storage, storageStale := readStorageCache(account, storageCacheFile)
	if storage != nil {
		r.EntitlementCheckedAt = storage.CheckedAt
		r.Entitlement = "none"
		if storage.Storage.PaidBytes > 0 {
			r.Entitlement, r.EntitlementSource = "active", "paid"
			if r.FamilyRole == "none" {
				r.DefaultInterfaces = []string{"icloud_web", "apple_account"}
			}
		} else if family != nil && !stale && family.Member && family.StorageKnown && family.StorageParticipating && family.StorageAvailable && family.StorageEnabled && storage.Storage.TotalBytes > 5<<30 {
			r.Entitlement, r.EntitlementSource = "active", "family"
		}
		if storageStale {
			r.Entitlement = "stale"
		}
	}
	switch {
	case accountguard.Check(account.Dir) != nil:
		r.Reason = "account_protected"
	case s.registrationInProgress(account) || !acceptedCheckpointReady(account.Dir, account.AppleID):
		r.Reason = "checkpoint_unavailable"
	case r.Entitlement != "active":
		r.Reason = "entitlement_" + r.Entitlement
	default:
		r.Ready = true
	}
	return r
}

func (s *Server) ProductionAccounts(ctx context.Context) ([]ProductionAccount, error) {
	if !s.beginBackendRequest(false) {
		return nil, errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	if err := s.syncWorkbenchAccounts(ctx); err != nil {
		return nil, err
	}
	var rows []struct {
		ID       string         `json:"id"`
		Region   string         `json:"region"`
		Metadata map[string]any `json:"metadata"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "accounts"}, &rows); err != nil {
		return nil, err
	}
	result := make([]ProductionAccount, 0, len(rows))
	for _, row := range rows {
		account := s.lookup(row.ID)
		if account == nil || account.AppleID == "" {
			continue
		}
		r := s.productionAccount(account)
		if accountguard.Check(account.Dir) == nil && !s.registrationInProgress(account) {
			if !s.accountStatus(account).Running {
				_, err := s.storedCodeConfig(account)
				r.DeviceCodeReady = err == nil
			} else {
				child, cancel := context.WithTimeout(ctx, time.Second)
				var live control.View
				r.DeviceCodeReady = s.callFor(child, account.Dir, "/view", nil, &live) == nil && live.CodeReady && slices.Contains(live.Capabilities, control.LocalCodeCapability)
				cancel()
			}
		}
		r.Region = row.Region
		r.Phone, _ = row.Metadata["phone"].(string)
		r.DeviceName, _ = row.Metadata["deviceName"].(string)
		r.RegistrationMethod, _ = row.Metadata["registrationMethod"].(string)
		r.BrowserMode, _ = row.Metadata["browserMode"].(string)
		r.RegistrationProxy, _ = row.Metadata["registrationProxy"].(string)
		r.RegistrationEgress, _ = row.Metadata["registrationEgress"].(string)
		r.ObservedExit, _ = row.Metadata["observedExit"].(string)
		result = append(result, r)
	}
	return result, nil
}

// ProductionPassword is host-only: the authenticated host must authorize the
// onboarding request. It does not create an export authorization or start login.
func (s *Server) ProductionPassword(ctx context.Context, workspace, appleID string) (string, error) {
	if !s.beginBackendRequest(false) {
		return "", errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	account, err := s.boundDeviceAccount(workspace, appleID)
	if err != nil {
		return "", err
	}
	eligible := func() bool {
		return accountguard.Check(account.Dir) == nil && !s.registrationInProgress(account) && acceptedCheckpointReady(account.Dir, account.AppleID)
	}
	if !eligible() {
		return "", errors.New("device_credentials_unavailable")
	}
	var saved struct {
		Password string `json:"password"`
		Email    string `json:"email"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "production_credentials", "id": workspace}, &saved); err != nil {
		return "", errors.New("device_credentials_unavailable")
	}
	if !strings.EqualFold(saved.Email, appleID) {
		return "", errors.New("device_account_identity_mismatch")
	}
	password := saved.Password
	if password == "" {
		var credentials control.BridgeCredentials
		if s.callFor(ctx, account.Dir, "/bridge-credentials", struct{}{}, &credentials) == nil && strings.EqualFold(credentials.AppleID, appleID) {
			password = credentials.Password
		}
	}
	if _, err = s.boundDeviceAccount(workspace, appleID); err != nil || !eligible() || password == "" {
		return "", errors.New("device_credentials_unavailable")
	}
	return password, nil
}
