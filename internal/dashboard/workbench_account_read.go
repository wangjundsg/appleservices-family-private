package dashboard

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	appleservices "github.com/Laky-64/appleservices"
	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
	"github.com/Laky-64/appleservices/internal/privatefs"
)

// Reuse the original device and the existing authentication helper. No new
// activation, SMS request, or notification listener is started here.
func (s *Server) refreshWorkbenchFamilyAuth(ctx context.Context, account *Account) error {
	if err := accountguard.Check(account.Dir); err != nil {
		return err
	}
	password := s.workbenchPassword(ctx, account.ID)
	if password == "" {
		return errFamilyCredentials
	}
	folder, err := os.MkdirTemp(account.Dir, ".family-auth-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(folder)
	if err = privatefs.EnsureDir(folder); err != nil {
		return err
	}
	checkpoint := filepath.Join(folder, "gsa.json")
	child, cancel := context.WithTimeout(ctx, 150*time.Second)
	defer cancel()
	cmd := exec.CommandContext(child, filepath.Join(filepath.Dir(s.config.Worker), "accountsetupcheck.exe"), "-dir", account.Dir, "-fresh-gsa", "-local-trusted-code", "-checkpoint", checkpoint, "-dump", filepath.Join(folder, "setup.html"))
	cmd.Dir = s.config.RepoRoot
	cmd.Env = append(filteredActivationEnv(account.AppleID), "APPLESERVICES_PASSWORD="+password)
	configureProcess(cmd)
	var evidence bytes.Buffer
	cmd.Stdout, cmd.Stderr = &evidence, &evidence
	if cmd.Run() != nil {
		data := evidence.Bytes()
		if len(data) > 2<<20 {
			data = data[len(data)-(2<<20):]
		}
		_ = os.WriteFile(filepath.Join(account.Dir, "family-auth-failure.log"), data, 0600)
		return errors.New("family_authentication_failed")
	}
	var original, fresh appleservices.Session
	if readRegisterJSON(filepath.Join(account.Dir, "session.json"), &original) != nil || readRegisterJSON(checkpoint, &fresh) != nil || !strings.EqualFold(fresh.AppleID, account.AppleID) || fresh.DSID == "" || fresh.DSID != original.DSID || fresh.Tokens["com.apple.gs.icloud.family.auth"] == "" || fresh.Tokens["com.apple.gs.icloud.auth"] == "" {
		return errors.New("family_authentication_binding_invalid")
	}
	return os.Rename(checkpoint, filepath.Join(account.Dir, "family-gsa.json"))
}

func (s *Server) workbenchFamilyRead(ctx context.Context, account *Account) control.Result {
	result := s.familyAction(ctx, account, false)
	if !result.OK && ctx.Err() == nil && account != nil && acceptedCheckpointReady(account.Dir, account.AppleID) {
		if err := s.refreshWorkbenchFamilyAuth(ctx, account); err != nil {
			return control.Result{Stage: "family_authentication_failed", Message: "家庭状态读取失败，自动恢复认证未完成"}
		}
		result = s.familyAction(ctx, account, false)
	}
	return result
}

func (s *Server) workbenchStorageRead(ctx context.Context, account *Account) control.Result {
	if account == nil || !acceptedCheckpointReady(account.Dir, account.AppleID) {
		return control.Result{Stage: "account_not_activated"}
	}
	if accountguard.Check(account.Dir) != nil {
		return protectedResult()
	}
	child, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	cmd := exec.CommandContext(child, filepath.Join(filepath.Dir(s.config.Worker), "icloudpurchase.exe"), "-dir", account.Dir, "-accepted", filepath.Join(account.Dir, "icloud-accepted.json"), "-storage-check-only")
	cmd.Dir = s.config.RepoRoot
	cmd.Env = filteredActivationEnv(account.AppleID)
	configureProcess(cmd)
	var output bytes.Buffer
	cmd.Stdout = &output
	if cmd.Run() != nil {
		return control.Result{Stage: "subscription_readback_required", Message: "容量状态读取未成功"}
	}
	for _, line := range bytes.Split(output.Bytes(), []byte("\n")) {
		var result control.Result
		if json.Unmarshal(line, &result) == nil && result.OK && result.Storage != nil {
			cacheSafeActionResult(account, &result)
			return result
		}
	}
	return control.Result{Stage: "subscription_readback_required"}
}
