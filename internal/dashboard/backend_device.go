package dashboard

import (
	"context"
	"errors"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/internal/accountguard"
)

type DeviceAccount = mailBridgeAccount

// ReadyAccounts preserves the existing explicit handoff and role eligibility.
func (s *Server) ReadyAccounts(ctx context.Context) ([]DeviceAccount, error) {
	if !s.beginBackendRequest(false) {
		return nil, errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	return s.bridgeAccounts(ctx), nil
}

func (s *Server) boundDeviceAccount(workspace, appleID string) (*Account, error) {
	account := s.lookup(workspace)
	if workspace == "" || strings.TrimSpace(appleID) == "" || account == nil || !strings.EqualFold(strings.TrimSpace(appleID), account.AppleID) {
		return nil, errors.New("device_account_identity_mismatch")
	}
	return account, nil
}

// DevicePassword is host-only and never grants or fabricates handoff permission.
func (s *Server) DevicePassword(ctx context.Context, workspace, appleID string) (string, error) {
	if !s.beginBackendRequest(false) {
		return "", errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	account, err := s.boundDeviceAccount(workspace, appleID)
	if err != nil {
		return "", err
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	credentials, ok := s.bridgeCredentials(ctx, account)
	if !ok {
		return "", errors.New("device_credentials_unavailable")
	}
	return credentials.Password, nil
}

// DeviceCode uses the same local provider as the former dashboard adapter.
// Existing imported accounts can refresh without reopening handoff authorization.
func (s *Server) DeviceCode(ctx context.Context, workspace, appleID string) (string, error) {
	if !s.beginBackendRequest(false) {
		return "", errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	account, err := s.boundDeviceAccount(workspace, appleID)
	if err != nil {
		return "", err
	}
	result := s.accountCode(ctx, account, account.Dir)
	if !result.OK || result.CodeKind == "circle" || len(result.Code) != 6 || strings.IndexFunc(result.Code, func(c rune) bool { return c < '0' || c > '9' }) >= 0 {
		return "", errors.New("device_code_unavailable")
	}
	if _, err := s.boundDeviceAccount(workspace, appleID); err != nil || accountguard.Check(account.Dir) != nil {
		return "", errors.New("device_account_identity_mismatch")
	}
	return result.Code, nil
}
