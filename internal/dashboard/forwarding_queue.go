package dashboard

import (
	"context"
	"errors"

	"github.com/Laky-64/appleservices/internal/accountguard"
)

// QueueForwarding is a host-only, idempotent replacement command. The host owns
// failure/version authorization; execution uses the normal prepare/drain/readback
// pipeline. Listing accounts never calls this method.
func (s *Server) QueueForwarding(ctx context.Context, workspaceID, requestKey, expectedOperation, expectedAddress string) (string, error) {
	if workspaceID == "" || len(requestKey) < 8 || len(requestKey) > 200 || expectedOperation == "" || expectedAddress == "" {
		return "", errors.New("forward_queue_identity_required")
	}
	if !s.beginBackendRequest(false) {
		return "", errors.New("apple_backend_stopping")
	}
	defer s.backend.requests.Done()
	account := s.lookup(workspaceID)
	if account == nil || accountguard.Check(account.Dir) != nil {
		return "", errors.New("forward_queue_account_unavailable")
	}
	if err := s.syncWorkbenchAccounts(ctx); err != nil {
		return "", err
	}
	var result struct {
		Task string `json:"task"`
	}
	if err := s.workbenchCall(ctx, map[string]any{"operation": "forward_queue", "account": workspaceID, "requestKey": requestKey, "expectedOperation": expectedOperation, "expectedAddress": expectedAddress}, &result); err != nil {
		return "", err
	}
	if result.Task == "" {
		return "", errors.New("forward_queue_receipt_missing")
	}
	return result.Task, nil
}
