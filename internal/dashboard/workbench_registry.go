package dashboard

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"time"

	"github.com/Laky-64/appleservices/internal/privatefs"
)

func (s *Server) workbenchRegistry(ctx context.Context) (bool, []*registryEntry, error) {
	if _, err := os.Stat(filepath.Join(s.workbenchRoot(), "workbench.sqlite3")); os.IsNotExist(err) {
		return false, nil, nil
	}
	var result struct {
		Active   bool             `json:"active"`
		Accounts []*registryEntry `json:"accounts"`
	}
	err := s.workbenchCall(ctx, map[string]any{"operation": "registry_read"}, &result)
	return result.Active, result.Accounts, err
}

func (s *Server) loadAccountRegistry() ([]*registryEntry, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	active, entries, err := s.workbenchRegistry(ctx)
	if err != nil || active {
		return entries, err
	}
	return loadRegistry(s.config.Dir, s.config.Dir)
}

func (s *Server) saveAccountRegistry(entries []*registryEntry) error {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	active, _, err := s.workbenchRegistry(ctx)
	if err != nil {
		return err // Never silently fall back to JSON after an SQLite failure.
	}
	if !active {
		return saveRegistry(s.config.Dir, entries)
	}
	return s.workbenchCall(ctx, map[string]any{"operation": "registry_write", "accounts": entries}, nil)
}

func (s *Server) migrateWorkbenchRegistry(ctx context.Context) error {
	s.accountsMu.Lock()
	defer s.accountsMu.Unlock()
	entries := make([]*registryEntry, 0, len(s.accounts))
	for _, a := range s.accounts {
		if a.AppleID == "" {
			return errors.New("registry_identity_required")
		}
		entries = append(entries, &registryEntry{ID: a.ID, Name: a.Name, AppleID: a.AppleID, Dir: a.Dir, CreatedAt: a.CreatedAt})
	}
	if err := privatefs.EnsureDir(filepath.Join(s.config.Dir, "workbench-backups")); err != nil {
		return errors.New("backup_directory_unavailable")
	}
	return s.workbenchCall(ctx, map[string]any{"operation": "registry_migrate", "accounts": entries, "panelRoot": s.registerRoot()}, nil)
}
