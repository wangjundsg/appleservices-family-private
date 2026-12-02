package dashboard

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	appleservices "github.com/Laky-64/appleservices"
	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
	"github.com/Laky-64/appleservices/nativeadi"
	"howett.net/plist"
)

// Every UI caller uses this entry. Device-query authentication is deliberately
// absent: only provider readiness, original identity and protection matter.
func (s *Server) accountCode(ctx context.Context, account *Account, dir string) control.Result {
	if accountguard.Check(dir) != nil {
		return protectedResult()
	}
	if account != nil && !s.accountStatus(account).Running {
		return s.stoppedAccountCode(ctx, account, storedDeviceCode)
	}
	var live control.View
	if s.callFor(ctx, dir, "/view", nil, &live) != nil || !slices.Contains(live.Capabilities, control.LocalCodeCapability) || !live.CodeReady {
		return control.Result{Stage: "code_provider_unavailable", Message: "取码组件尚未就绪或版本不支持独立生成；与设备管理会话是否在线无关"}
	}
	var result control.Result
	if s.callFor(ctx, dir, "/action", control.Action{Action: "code"}, &result) != nil {
		return control.Result{Stage: "code_generation_failed", Message: "取码组件暂时不可用，请稍后再试"}
	}
	return result
}

// Reuse the existing provisioned identity; never start a login or APS listener.
func storedDeviceCode(ctx context.Context, cfg nativeadi.Config) (string, error) {
	client, err := nativeadi.NewClient(cfg)
	if err != nil {
		return "", err
	}
	defer client.Close()
	if err := client.Start(ctx); err != nil {
		return "", err
	}
	return client.Code(ctx)
}

func (s *Server) stoppedAccountCode(parent context.Context, account *Account, generate func(context.Context, nativeadi.Config) (string, error)) control.Result {
	if account == nil {
		return control.Result{Stage: "account_not_found", Message: "账号不存在"}
	}
	if accountguard.Check(account.Dir) != nil {
		return protectedResult()
	}
	// Share the launch gate so a concurrent click/reconnect cannot open this
	// identity twice. Running workers retain ownership of their code provider.
	if !s.launchMu.TryLock() {
		return control.Result{Stage: "code_busy", Message: "正在启动或生成验证码，请稍后再试"}
	}
	defer s.launchMu.Unlock()
	if s.accountStatus(account).Running || s.registrationInProgress(account) {
		return control.Result{Stage: "code_busy", Message: "账号后台正在处理请求，请稍后再试"}
	}
	cfg, err := s.storedCodeConfig(account)
	if err != nil {
		return control.Result{Stage: "code_identity_unavailable", Message: "原设备取码资料不完整，无法生成验证码；未重新登录"}
	}
	ctx, cancel := context.WithTimeout(parent, 30*time.Second)
	defer cancel()
	if ctx.Err() != nil {
		return control.Result{Stage: "canceled", Message: "验证码生成已取消"}
	}
	code, err := generate(ctx, cfg)
	if accountguard.Check(account.Dir) != nil {
		return protectedResult()
	}
	if ctx.Err() != nil {
		return control.Result{Stage: "canceled", Message: "验证码生成超时或已取消，请稍后再试"}
	}
	if err != nil || len(code) != 6 || strings.IndexFunc(code, func(r rune) bool { return r < '0' || r > '9' }) >= 0 {
		return control.Result{Stage: "code_generation_failed", Message: "本机验证码生成失败；未重新登录或发送短信"}
	}
	return control.Result{OK: true, Code: code, CodeKind: "local", HideAt: time.Now().Add(time.Minute).UTC(), Message: "已使用原设备生成验证码"}
}

func (s *Server) storedCodeConfig(account *Account) (nativeadi.Config, error) {
	missing := errors.New("code_identity_unavailable")
	if account == nil || accountguard.Check(account.Dir) != nil {
		return nativeadi.Config{}, missing
	}
	if !acceptedCheckpointReady(account.Dir, account.AppleID) {
		return nativeadi.Config{}, missing
	}
	var device appleservices.Device
	data, err := os.ReadFile(filepath.Join(account.Dir, "device.json"))
	if err != nil || json.Unmarshal(data, &device) != nil || len(device.Identifier) != 16 || device.SerialNumber == "" {
		return nativeadi.Config{}, missing
	}
	profile := filepath.Join(account.Dir, "native-adi")
	var hardware struct {
		Push struct {
			Token []byte `plist:"token"`
		} `plist:"push"`
	}
	data, err = os.ReadFile(filepath.Join(profile, "hw_info.plist"))
	if err != nil {
		return nativeadi.Config{}, missing
	}
	if _, err = plist.Unmarshal(data, &hardware); err != nil || len(hardware.Push.Token) != 32 {
		return nativeadi.Config{}, missing
	}
	// The native helper may provision an empty profile. This path must only
	// reuse an existing one, never silently create replacement device assets.
	if info, err := os.Stat(filepath.Join(profile, "anisette_test", "state.plist")); err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
		return nativeadi.Config{}, missing
	}
	return nativeadi.Config{LibraryPath: s.config.Library, ProfileDir: profile, Python: s.config.Python, Identifier: device.Identifier, Serial: device.SerialNumber, PushToken: hardware.Push.Token}, nil
}
