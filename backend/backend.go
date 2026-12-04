// Package backend embeds the Apple account engine in an authenticated host.
package backend

import (
	"context"
	"net/http"

	"github.com/Laky-64/appleservices/internal/dashboard"
)

type Config = dashboard.Config
type ForwardingReadback = dashboard.ForwardingReadback
type DeviceAccount = dashboard.DeviceAccount
type ProductionAccount = dashboard.ProductionAccount

type Backend struct{ server *dashboard.Server }

func New(config Config, callbackURL string) (*Backend, error) {
	s, err := dashboard.NewBackend(config, callbackURL)
	if err != nil {
		return nil, err
	}
	return &Backend{server: s}, nil
}

func (b *Backend) Handler() http.Handler           { return b.server.BackendHandler() }
func (b *Backend) CallbackHandler() http.Handler   { return b.server.CallbackHandler() }
func (b *Backend) Run(ctx context.Context) error   { return b.server.RunBackend(ctx) }
func (b *Backend) Close(ctx context.Context) error { return b.server.CloseBackend(ctx) }

func (b *Backend) ReadForwarding(ctx context.Context, workspace, operation string) (ForwardingReadback, error) {
	return b.server.ReadForwarding(ctx, workspace, operation)
}

// QueueForwarding queues an explicit automatic replacement after the host has
// verified a failed binding. requestKey identifies that failed binding operation.
func (b *Backend) QueueForwarding(ctx context.Context, workspaceID, requestKey, expectedOperation, expectedAddress string) (string, error) {
	return b.server.QueueForwarding(ctx, workspaceID, requestKey, expectedOperation, expectedAddress)
}

func (b *Backend) ReadyAccounts(ctx context.Context) ([]DeviceAccount, error) {
	return b.server.ReadyAccounts(ctx)
}

func (b *Backend) Password(ctx context.Context, workspace, appleID string) (string, error) {
	return b.server.DevicePassword(ctx, workspace, appleID)
}

func (b *Backend) DeviceCode(ctx context.Context, workspace, appleID string) (string, error) {
	return b.server.DeviceCode(ctx, workspace, appleID)
}

func (b *Backend) ProductionAccounts(ctx context.Context) ([]ProductionAccount, error) {
	return b.server.ProductionAccounts(ctx)
}

func (b *Backend) ProductionPassword(ctx context.Context, workspace, appleID string) (string, error) {
	return b.server.ProductionPassword(ctx, workspace, appleID)
}
