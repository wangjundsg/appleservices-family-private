package dashboard

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
)

// Adapter only: Python decides when to advance; these actions reuse existing
// account login and activation code. Unknown writes are never retried here.
type handoffInput struct {
	Email    string             `json:"email"`
	Password string             `json:"password"`
	Handoff  string             `json:"handoff"`
	Family   registrationFamily `json:"family"`
}

type registrationContextKey struct{}

type handoffReceipt struct {
	Digest string         `json:"digest"`
	State  string         `json:"state"`
	Result map[string]any `json:"result,omitempty"`
}

func (s *Server) handoffAccount(input handoffInput) *Account {
	key := sha256.Sum256([]byte(normalizedRegistrationEmail(input.Email)))
	return s.lookup("auto-" + hex.EncodeToString(key[:12]))
}

func (s *Server) attachRegistration(id string, input handoffInput) (*Account, error) {
	s.accountsMu.Lock()
	defer s.accountsMu.Unlock()
	key := sha256.Sum256([]byte(normalizedRegistrationEmail(input.Email)))
	accountID := "auto-" + hex.EncodeToString(key[:12])
	for _, account := range s.accounts {
		if normalizedRegistrationEmail(account.AppleID) == normalizedRegistrationEmail(input.Email) {
			if account.ID != accountID {
				return nil, os.ErrExist
			}
			var origin struct {
				JobID string `json:"job_id"`
			}
			if readRegisterJSON(filepath.Join(account.Dir, "registration-origin.json"), &origin) != nil || origin.JobID != id {
				return nil, os.ErrExist
			}
			return account, nil
		}
	}
	if s.registryNote != "" {
		return nil, os.ErrInvalid
	}
	dir := filepath.Join(accountsDir(s.config.Dir), accountID)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	if _, err := os.Stat(filepath.Join(dir, "device.json")); os.IsNotExist(err) {
		if err = provisionIdentity(dir); err != nil {
			return nil, err
		}
	}
	if err := writeRegisterJSON(filepath.Join(dir, "registration-origin.json"), map[string]string{"job_id": id}); err != nil {
		return nil, err
	}
	account := &Account{ID: accountID, Name: "Apple " + id[len(id)-6:], AppleID: input.Email, Dir: dir, CreatedAt: time.Now().UTC().Format(time.RFC3339)}
	entries := make([]*registryEntry, 0, len(s.accounts)+1)
	for _, a := range append(append([]*Account(nil), s.accounts...), account) {
		entries = append(entries, &registryEntry{ID: a.ID, Name: a.Name, AppleID: a.AppleID, Dir: a.Dir, CreatedAt: a.CreatedAt})
	}
	if err := s.saveAccountRegistry(entries); err != nil {
		return nil, err
	}
	s.accounts = append(s.accounts, account)
	return account, nil
}

func (s *Server) serveRegistrationHandoff(w http.ResponseWriter, r *http.Request, id string) {
	var body struct {
		Action   string `json:"action"`
		Code     string `json:"code"`
		Terms    string `json:"terms"`
		Plan     string `json:"plan"`
		Recovery int    `json:"recovery,omitempty"`
	}
	if !readJSON(w, r, &body) {
		return
	}
	var input handoffInput
	folder := s.registerFolder(id)
	if readRegisterJSON(filepath.Join(folder, "input.json"), &input) != nil || input.Handoff != "dashboard" {
		http.Error(w, `{"state":"unknown"}`, 409)
		return
	}
	ctx, cancel := context.WithTimeout(context.WithValue(r.Context(), registrationContextKey{}, true), 235*time.Second)
	defer cancel()
	account := s.handoffAccount(input)
	if body.Action == "observe" {
		value := map[string]any{"ok": true, "attached": account != nil}
		if account != nil {
			status := s.accountStatus(account)
			value["worker_pid"] = status.PID
			for _, reason := range []string{"automatic_activation_unauthorized", "automatic_activation_nac_failed", "automatic_activation_delegate_refused", "automatic_activation_terms_unavailable", "automatic_activation_terms_unconfirmed", "automatic_activation_runtime_unavailable"} {
				if status.FailureReason == reason {
					value["failure_reason"] = reason
				}
			}
			value["gsa_verified"] = verifiedGSACheckpointReady(account.Dir, account.AppleID) && (!status.Running || (status.State != "initializing" && status.State != "signing_in" && status.State != "awaiting_sms" && status.State != "awaiting_existing_sms"))
			value["activated"] = acceptedCheckpointReady(account.Dir, account.AppleID)
			value["waiting_sms"] = status.Running && (status.State == "awaiting_sms" || status.State == "awaiting_existing_sms")
			value["sms_request_needed"] = status.Running && status.State == "awaiting_existing_sms"
			value["online"] = status.Running && status.Authenticated
			value["installation_visible"] = status.InstallationVisible
			value["device_count"] = status.DeviceCount
			value["running"] = status.Running
			value["failed"] = !status.Running && status.State == "failed"
			// Existing worker diagnostics stay private; only recognize the fixed rate-limit marker.
			if workerRateLimited(account.Dir) {
				value["state"] = "rate_limited"
			}
		}
		json.NewEncoder(w).Encode(value)
		return
	}
	// Creation workers have independent accounts; serialize shared native startup
	// rather than treating another account's in-flight callback as an unknown write.
	s.handoffMu.Lock()
	defer s.handoffMu.Unlock()
	if ctx.Err() != nil {
		json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown", "reason": "handoff_queue_timeout"})
		return
	}
	account = s.handoffAccount(input)
	mutating := body.Action == "attach" || body.Action == "start" || body.Action == "sms" || body.Action == "activate" || body.Action == "activate-saved" || body.Action == "resume"
	mutating = mutating || body.Action == "restart-activation" || body.Action == "sms-restart" || body.Action == "request-sms"
	mutating = mutating || body.Action == "subscription-cancel" || body.Action == "subscription-auth" || body.Action == "subscription-buy" || body.Action == "family-create" || body.Action == "family-share" || body.Action == "family-join" || body.Action == "family-join-storage"
	receiptFile := filepath.Join(folder, "handoff-actions.json")
	receiptKey := body.Action
	if body.Recovery < 0 || (body.Recovery != 0 && body.Action != "restart-activation" && body.Action != "sms-restart" && body.Action != "request-sms") {
		http.Error(w, `{"state":"unknown"}`, 400)
		return
	}
	if body.Recovery > 0 {
		receiptKey += ":" + strconv.Itoa(body.Recovery)
	}
	receipts := map[string]handoffReceipt{}
	encoded, _ := json.Marshal(body)
	digest := sha256.Sum256(encoded)
	intent := handoffReceipt{Digest: hex.EncodeToString(digest[:]), State: "intent"}
	prerequisite := ""
	switch body.Action {
	case "family-share":
		prerequisite = "family-create"
	case "family-join-storage":
		prerequisite = "family-join"
	case "family-verify":
		if input.Family.Role == "organizer" {
			prerequisite = "family-share"
		} else {
			prerequisite = "family-join-storage"
		}
	case "subscription-buy":
		if body.Plan == "storage-skill-purchase-us" {
			prerequisite = "subscription-auth"
		}
	}
	if mutating || prerequisite != "" {
		if err := readRegisterJSON(receiptFile, &receipts); err != nil && !os.IsNotExist(err) {
			json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown"})
			return
		}
	}
	if prerequisite != "" && receipts[prerequisite].State != "succeeded" {
		json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown", "reason": "family_readback_required"})
		return
	}
	if body.Recovery > 0 {
		prior := ""
		if body.Action == "sms-restart" || body.Action == "request-sms" {
			prior = "restart-activation:" + strconv.Itoa(body.Recovery)
		} else if body.Recovery > 1 {
			prior = "restart-activation:" + strconv.Itoa(body.Recovery-1)
			if body.Recovery == 2 && receipts[prior].State == "" {
				prior = "restart-activation"
			}
		}
		if prior != "" && receipts[prior].State != "succeeded" {
			json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown"})
			return
		}
	}
	if body.Action == "request-sms" && body.Recovery == 0 && receipts["start"].State != "succeeded" {
		json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown"})
		return
	}
	if mutating {
		if prior, exists := receipts[receiptKey]; exists {
			if prior.State == "succeeded" && prior.Digest == intent.Digest {
				json.NewEncoder(w).Encode(prior.Result)
				return
			} else if body.Action != "start" || prior.State != "not_started" || prior.Digest != intent.Digest {
				json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown"})
				return
			}
		}
		receipts[receiptKey] = intent
		if writeRegisterJSON(receiptFile, receipts) != nil {
			json.NewEncoder(w).Encode(map[string]any{"ok": false, "state": "unknown"})
			return
		}
	}
	var value map[string]any
	if strings.HasPrefix(body.Action, "subscription-") || strings.HasPrefix(body.Action, "family-") {
		value = s.registrationFamilyAction(ctx, account, input, body.Action, body.Plan)
	} else {
		var result control.Result
		switch body.Action {
		case "attach":
			var err error
			account, err = s.attachRegistration(id, input)
			result.OK = err == nil
		case "start", "restart-activation":
			if account != nil {
				if body.Action == "restart-activation" {
					status := s.accountStatus(account)
					var receipt pipelineReceipt
					if readRegisterJSON(filepath.Join(folder, "result.json"), &receipt) != nil || !receipt.AccountCreated || status.Running || status.State != "failed" || acceptedCheckpointReady(account.Dir, account.AppleID) {
						break
					}
					if err := archiveActivationAttempt(account.Dir); err != nil {
						break
					}
				}
				result = s.startAccount(ctx, account, credentials{AppleID: input.Email, Password: input.Password, TwoFactor: "sms-existing"})
			}
		case "request-sms":
			if account != nil && s.accountStatus(account).State == "awaiting_existing_sms" {
				if s.callFor(ctx, account.Dir, "/action", control.Action{Action: "resend-sms"}, &result) != nil {
					result.OK = false
				}
			}
		case "sms", "sms-restart":
			if account != nil && registrationOTPPattern.MatchString(body.Code) {
				if s.callFor(ctx, account.Dir, "/action", control.Action{Action: "submit-sms", Code: body.Code}, &result) != nil {
					result.OK = false
				}
			}
		case "plan":
			result = s.activationAction(ctx, account, false, "")
		case "activate":
			result = s.activationAction(ctx, account, true, body.Terms)
		case "activate-saved":
			// Failed first activations must start with fresh authentication.
			result = control.Result{Stage: "activation-fresh-login-required"}
		case "resume":
			if account != nil {
				if s.accountStatus(account).Running && s.accountStatus(account).Authenticated {
					result.OK = true
				} else if input.Family.Role == "organizer" {
					result = s.startInMode(ctx, account.Dir, credentials{AppleID: input.Email, Password: input.Password, TwoFactor: "sms"}, account, true)
				} else {
					result = s.startSavedAccount(ctx, account)
				}
			}
		case "stop":
			if account != nil {
				result.OK = s.stopIn(ctx, account.Dir) == nil
			}
		default:
			http.Error(w, `{"state":"unknown"}`, 400)
			return
		}
		value = map[string]any{"ok": result.OK}
		if result.WorkerPID != 0 {
			value["worker_pid"] = result.WorkerPID
		}
		if account != nil {
			value["account_id"] = account.ID
		}
		if result.Activation != nil {
			value["terms"] = activationTuple(result.Activation)
		}
		if !result.OK {
			value["state"] = "unknown"
			if body.Action == "activate-saved" {
				value["stage"] = result.Stage
			}
			// Only pre-login failures prove that retrying start cannot repeat a login.
			if body.Action == "start" && startPreflightStage(result.Stage) {
				value["state"] = "not_started"
				value["reason"] = "panel_start_preflight_failed"
				value["stage"] = result.Stage
				value["message"] = result.Message
			}
		}
	}
	if mutating && (value["ok"] == true || value["state"] == "not_started") {
		intent.State, intent.Result = "succeeded", value
		if value["state"] == "not_started" {
			intent.State = "not_started"
		}
		receipts[receiptKey] = intent
		if writeRegisterJSON(receiptFile, receipts) != nil {
			value = map[string]any{"ok": false, "state": "unknown"}
		}
	}
	json.NewEncoder(w).Encode(value)
}

func archiveActivationAttempt(dir string) error {
	backup, err := os.MkdirTemp(dir, "activation-before-restart-")
	if err != nil {
		return err
	}
	for _, name := range []string{"session.json", "runtime.json", "daemon.err.log", "daemon.out.log"} {
		data, err := os.ReadFile(filepath.Join(dir, name))
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return err
		}
		if err := os.WriteFile(filepath.Join(backup, name), data, 0600); err != nil {
			return err
		}
	}
	return nil
}

func (s *Server) activateSavedRegistration(ctx context.Context, account *Account) control.Result {
	if account == nil || !verifiedGSACheckpointReady(account.Dir, account.AppleID) {
		return control.Result{Stage: "activation-session"}
	}
	if accountguard.Check(account.Dir) != nil {
		return protectedResult()
	}
	if acceptedCheckpointReady(account.Dir, account.AppleID) {
		return control.Result{OK: true}
	}
	if !s.launchMu.TryLock() {
		return control.Result{Stage: "activation-busy"}
	}
	defer s.launchMu.Unlock()
	if s.accountStatus(account).Running {
		return control.Result{Stage: "activation-busy"}
	}
	output, err := runActivationCommand(ctx, s.config.RepoRoot, account.AppleID, s.config.Worker,
		"-native-adi", "-activate-saved", "-dir", account.Dir, "-python", s.config.Python)
	stage := "activation-saved"
	for _, phase := range []string{"nac_failed", "runtime_unavailable", "delegate_refused", "terms_unavailable", "terms_unconfirmed", "checkpoint_missing", "checkpoint_binding_failed"} {
		if strings.Contains(string(output), "automatic_activation_"+phase) {
			stage = "activation-" + phase
		}
	}
	return control.Result{OK: err == nil && acceptedCheckpointReady(account.Dir, account.AppleID), Stage: stage}
}

func startPreflightStage(stage string) bool {
	for _, prefix := range []string{"native-route-", "gsa-route-", "verification-route-", "nac-worker-route-", "nac-session-route-", "aps-route-", "mac-aps-direct-"} {
		for _, phase := range []string{"connect", "tls", "http", "config"} {
			if stage == prefix+phase {
				return true
			}
		}
	}
	return stage == "native-proxy" || stage == "native-library" || stage == "native-runtime"
}

func workerRateLimited(dir string) bool {
	f, err := os.Open(filepath.Join(dir, "daemon.err.log"))
	if err != nil {
		return false
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return false
	}
	start := info.Size() - 65536
	if start < 0 {
		start = 0
	}
	_, _ = f.Seek(start, 0)
	buf := make([]byte, 65536)
	n, _ := f.Read(buf)
	return registrationRatePattern.Match(buf[:n])
}
