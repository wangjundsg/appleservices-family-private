package dashboard

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"time"

	appleservices "github.com/Laky-64/appleservices"
	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
	"github.com/Laky-64/appleservices/nativeadi"
	"howett.net/plist"
)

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
	missing := control.Result{Stage: "code_identity_unavailable", Message: "原设备取码资料不完整，无法生成验证码；未重新登录"}
	if !acceptedCheckpointReady(account.Dir, account.AppleID) {
		return missing
	}
	var device appleservices.Device
	data, err := os.ReadFile(filepath.Join(account.Dir, "device.json"))
	if err != nil || json.Unmarshal(data, &device) != nil || len(device.Identifier) != 16 || device.SerialNumber == "" {
		return missing
	}
	profile := filepath.Join(account.Dir, "native-adi")
	var hardware struct {
		Push struct {
			Token []byte `plist:"token"`
		} `plist:"push"`
	}
	data, err = os.ReadFile(filepath.Join(profile, "hw_info.plist"))
	if err != nil {
		return missing
	}
	if _, err = plist.Unmarshal(data, &hardware); err != nil || len(hardware.Push.Token) != 32 {
		return missing
	}
	// The native helper may provision an empty profile. This path must only
	// reuse an existing one, never silently create replacement device assets.
	if info, err := os.Stat(filepath.Join(profile, "anisette_test", "state.plist")); err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
		return missing
	}
	ctx, cancel := context.WithTimeout(parent, 30*time.Second)
	defer cancel()
	if ctx.Err() != nil {
		return control.Result{Stage: "canceled", Message: "验证码生成已取消"}
	}
	code, err := generate(ctx, nativeadi.Config{LibraryPath: s.config.Library, ProfileDir: profile, Python: s.config.Python, Identifier: device.Identifier, Serial: device.SerialNumber, PushToken: hardware.Push.Token})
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
