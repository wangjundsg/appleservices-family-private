package dashboard

import (
	"context"
	"errors"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/icloud"
	"github.com/Laky-64/appleservices/internal/accountguard"
)

type ForwardingReadback struct {
	WorkspaceID string    `json:"workspace_id"`
	AccountID   string    `json:"account_id"`
	AppleID     string    `json:"apple_id"`
	DSID        string    `json:"-"`
	Operation   string    `json:"operation"`
	Provider    string    `json:"provider"`
	Address     string    `json:"address"`
	Observed    string    `json:"observed"`
	ObservedAt  time.Time `json:"observed_at"`
}

// ReadForwarding is host-only: the caller supplies identity and operation, never
// an asserted observation. It does not authenticate, send codes, or change Apple.
func (s *Server) ReadForwarding(ctx context.Context, workspace, operation string) (ForwardingReadback, error) {
	return s.readForwarding(ctx, workspace, operation, func(ctx context.Context, account *Account) (*icloud.HideMyEmailInfo, string, error) {
		client, err := icloud.NewHideMyEmailClient(account.Dir, account.AppleID)
		if err != nil {
			return nil, "", err
		}
		return client.ListWithIdentity(ctx)
	})
}

func (s *Server) readForwarding(ctx context.Context, workspace, operation string, observe func(context.Context, *Account) (*icloud.HideMyEmailInfo, string, error)) (ForwardingReadback, error) {
	var proof ForwardingReadback
	if workspace == "" || operation == "" {
		return proof, errors.New("forward_readback_identity_required")
	}
	if !s.beginBackendRequest(true) {
		return proof, errors.New("apple_backend_stopping")
	}
	defer s.backend.callbacks.Done()
	account := s.lookup(workspace)
	if account == nil || accountguard.Check(account.Dir) != nil {
		return proof, errors.New("forward_readback_account_unavailable")
	}
	ctx, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()
	if err := s.workbenchCall(ctx, map[string]any{"operation": "forward_readback_binding", "id": operation, "account": workspace}, &proof); err != nil {
		return ForwardingReadback{}, err
	}
	if proof.WorkspaceID != workspace || proof.Operation != operation || !strings.EqualFold(proof.AppleID, account.AppleID) {
		return ForwardingReadback{}, errors.New("forward_readback_identity_mismatch")
	}
	info, dsid, err := observe(ctx, account)
	if err != nil || info == nil {
		return ForwardingReadback{}, errors.New("forward_readback_unavailable")
	}
	if !forwardTarget(info, proof.Address) {
		return ForwardingReadback{}, errors.New("forward_readback_mismatch")
	}
	if dsid == "" || len(dsid) > 32 || strings.IndexFunc(dsid, func(c rune) bool { return c < '0' || c > '9' }) >= 0 {
		return ForwardingReadback{}, errors.New("forward_readback_identity_unavailable")
	}
	var current ForwardingReadback
	if err := s.workbenchCall(ctx, map[string]any{"operation": "forward_readback_binding", "id": operation, "account": workspace}, &current); err != nil || current != proof || accountguard.Check(account.Dir) != nil {
		return ForwardingReadback{}, errors.New("forward_readback_binding_changed")
	}
	proof.Observed, proof.ObservedAt = info.SelectedForward, time.Now().UTC()
	proof.DSID = dsid
	return proof, nil
}
