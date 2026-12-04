package dashboard

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"net/mail"
	"os"
	"path/filepath"
	"strings"

	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
	"github.com/Laky-64/appleservices/internal/privatefs"
)

// EnsureAccountResult contains identity and observed progress, never credentials.
// WorkspaceID permits mapping only; Ready does not grant production entitlement.
type EnsureAccountResult struct {
	WorkspaceID       string `json:"workspaceId"`
	AppleID           string `json:"appleId"`
	Stage             string `json:"stage"`
	NeedsVerification bool   `json:"needsVerification"`
	Ready             bool   `json:"ready"`
	Reason            string `json:"reason,omitempty"`
}

type ensureAccountStartKey struct{}

type ensureAccountReceipt struct {
	AppleID     string `json:"appleId"`
	WorkspaceID string `json:"workspaceId,omitempty"`
	Phase       string `json:"phase"`
	PID         int    `json:"pid,omitempty"`
	Reason      string `json:"reason,omitempty"`
}

func ensureAccountHash(value string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(value))) }

func (s *Server) ensureAccountRoot() string {
	return filepath.Join(s.workbenchRoot(), "assets", "host-account-ensure")
}

// EnsureAccount is host-only. Its durable identity receipt deliberately never
// retries authentication, even with a new key; recovery remains an explicit action.
func (s *Server) EnsureAccount(ctx context.Context, stableOperationKey, appleID, savedPassword string) (EnsureAccountResult, error) {
	return s.ensureAccount(ctx, stableOperationKey, appleID, savedPassword, s.startAccount)
}

func (s *Server) ensureAccount(ctx context.Context, key, appleID, password string, start func(context.Context, *Account, credentials) control.Result) (EnsureAccountResult, error) {
	appleID = strings.ToLower(strings.TrimSpace(appleID))
	parsed, err := mail.ParseAddress(appleID)
	if len(key) < 8 || len(key) > 200 || len(appleID) > 254 || err != nil || parsed.Address != appleID || parsed.Name != "" || !strings.Contains(appleID, "@") {
		return EnsureAccountResult{}, errors.New("ensure_account_identity_required")
	}
	if s.backend == nil || !s.beginBackendRequest(false) {
		return EnsureAccountResult{}, errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	s.ensureMu.Lock()
	defer s.ensureMu.Unlock()
	if err := ctx.Err(); err != nil {
		return EnsureAccountResult{}, err
	}
	if s.registryNote != "" {
		return EnsureAccountResult{}, errors.New("registry_unavailable_requires_review")
	}
	root := s.ensureAccountRoot()
	if err := privatefs.EnsureDir(root); err != nil {
		return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
	}
	claimPath := filepath.Join(root, "request-"+ensureAccountHash(key)+".json")
	var claim struct {
		AppleID string `json:"appleId"`
	}
	if err := readRegisterJSON(claimPath, &claim); err == nil {
		if claim.AppleID != appleID {
			return EnsureAccountResult{}, errors.New("ensure_account_idempotency_conflict")
		}
	} else if !os.IsNotExist(err) {
		return EnsureAccountResult{}, errors.New("ensure_account_receipt_invalid")
	} else {
		claim.AppleID = appleID
		if writeRegisterJSON(claimPath, claim) != nil {
			return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
		}
	}
	path := filepath.Join(root, "account-"+ensureAccountHash(appleID)+".json")
	var receipt ensureAccountReceipt
	err = readRegisterJSON(path, &receipt)
	if err == nil {
		if receipt.AppleID != appleID || receipt.Phase == "" {
			return EnsureAccountResult{}, errors.New("ensure_account_receipt_invalid")
		}
		// A crash after registry persistence can leave the receipt unbound.
		// Recover its identity, never replay directory creation or worker start.
		if receipt.WorkspaceID == "" {
			account, err := s.ensureAccountIdentity(appleID)
			if err != nil {
				return EnsureAccountResult{}, err
			}
			if account != nil {
				receipt.WorkspaceID = account.ID
				if writeRegisterJSON(path, receipt) != nil {
					return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
				}
			}
		}
		return s.readEnsureAccount(ctx, receipt, password)
	}
	if !os.IsNotExist(err) {
		return EnsureAccountResult{}, errors.New("ensure_account_receipt_invalid")
	}
	account, err := s.ensureAccountIdentity(appleID)
	if err != nil {
		return EnsureAccountResult{}, err
	}
	if password == "" {
		return EnsureAccountResult{}, errors.New("ensure_account_password_required")
	}
	receipt = ensureAccountReceipt{AppleID: appleID, Phase: "allocating"}
	if account != nil {
		receipt.WorkspaceID = account.ID
	}
	// This intent precedes every possible workspace side effect.
	if writeRegisterJSON(path, receipt) != nil {
		return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
	}
	if account == nil {
		_, id := s.addAccountWorkspace(credentials{AppleID: appleID, Password: password})
		if id != "" {
			account = s.lookup(id)
		}
		if account == nil {
			return s.readEnsureAccount(ctx, receipt, "")
		}
	}
	if !strings.EqualFold(account.AppleID, appleID) {
		return EnsureAccountResult{}, errors.New("ensure_account_identity_conflict")
	}
	receipt.WorkspaceID, receipt.Phase = account.ID, "bound"
	if writeRegisterJSON(path, receipt) != nil {
		return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
	}
	observed, err := s.readEnsureAccount(ctx, receipt, password)
	if err != nil || observed.Stage == "blocked" || observed.Stage == "ready" || observed.Stage == "authenticating" || observed.NeedsVerification {
		return observed, err
	}
	if s.registrationInProgress(account) || s.pipelineAccount(account) || s.forwardingBusy(ctx, account.ID) {
		receipt.Reason = "account_task_active"
	} else {
		receipt.Phase = "start_intent"
		if writeRegisterJSON(path, receipt) != nil {
			return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
		}
		if err := ctx.Err(); err != nil {
			return EnsureAccountResult{}, err
		}
		result := start(context.WithValue(ctx, ensureAccountStartKey{}, true), account, credentials{AppleID: appleID, Password: password, TwoFactor: "sms"})
		if result.OK {
			receipt.Phase, receipt.PID = "started", result.WorkerPID
		} else {
			receipt.Phase, receipt.Reason = "needs_review", "authentication_start_unconfirmed"
			switch result.Stage {
			case "account_protected", "forward_account_busy", "account_task_active", "account_task_state_unavailable", "native-library", "native-runtime", "mac-aps", "activation_evidence_archive_failed":
				receipt.Reason = result.Stage
			}
		}
	}
	if writeRegisterJSON(path, receipt) != nil {
		return EnsureAccountResult{}, errors.New("ensure_account_storage_unavailable")
	}
	return s.readEnsureAccount(ctx, receipt, "")
}

func (s *Server) ensureAccountIdentity(appleID string) (*Account, error) {
	s.accountsMu.Lock()
	defer s.accountsMu.Unlock()
	var found *Account
	for _, account := range s.accounts {
		if strings.EqualFold(account.AppleID, appleID) {
			if found != nil {
				return nil, errors.New("ensure_account_identity_ambiguous")
			}
			found = account
		} else if account.AppleID == "" && strings.EqualFold(account.Name, strings.SplitN(appleID, "@", 2)[0]) {
			return nil, errors.New("ensure_account_identity_unverified")
		}
	}
	return found, nil
}

func (s *Server) readEnsureAccount(ctx context.Context, receipt ensureAccountReceipt, password string) (EnsureAccountResult, error) {
	result := EnsureAccountResult{AppleID: receipt.AppleID, WorkspaceID: receipt.WorkspaceID, Stage: "needs_review", Reason: receipt.Reason}
	if receipt.WorkspaceID == "" {
		result.Reason = "workspace_creation_requires_readback"
		return result, nil
	}
	account := s.lookup(receipt.WorkspaceID)
	if account == nil || !strings.EqualFold(account.AppleID, receipt.AppleID) {
		return EnsureAccountResult{}, errors.New("ensure_account_identity_conflict")
	}
	if accountguard.Check(account.Dir) != nil {
		result.Stage, result.Reason = "blocked", "account_protected"
		return result, nil
	}
	// Atomic fill preserves a newer password and all existing metadata/region.
	if err := s.workbenchCall(ctx, map[string]any{"operation": "ensure_account_credentials", "id": account.ID, "email": account.AppleID, "device_dir": account.Dir, "password": password}, nil); err != nil {
		return EnsureAccountResult{}, err
	}
	status := s.accountStatus(account)
	switch {
	case status.Running && status.VerificationRequired:
		result.Stage, result.NeedsVerification, result.Reason = "verification_required", true, ""
	case status.Running && status.Authenticated && status.InstallationVisible && acceptedCheckpointReady(account.Dir, account.AppleID):
		result.Stage, result.Ready, result.Reason = "ready", true, ""
	case status.Running:
		result.Stage, result.Reason = "authenticating", ""
	case receipt.PID > 0 && s.ownsIn(receipt.PID, account.Dir):
		result.Stage, result.Reason = "starting", ""
	default:
		if result.Reason == "" {
			result.Reason = "authentication_requires_readback"
		}
	}
	return result, nil
}
