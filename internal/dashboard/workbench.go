package dashboard

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/internal/accountguard"
	"github.com/Laky-64/appleservices/internal/control"
	"github.com/Laky-64/appleservices/internal/privatefs"
)

func (s *Server) workbenchRoot() string { return filepath.Join(s.config.Dir, "workbench") }

func (s *Server) workbenchCall(ctx context.Context, request any, result any) error {
	if err := privatefs.EnsureDir(s.workbenchRoot()); err != nil {
		return errors.New("workbench_storage_unavailable")
	}
	input, err := json.Marshal(request)
	if err != nil {
		return err
	}
	python := s.config.Python
	if python == "" {
		python = "python"
	}
	command := exec.CommandContext(ctx, python, filepath.Join(s.config.RepoRoot, "tools", "apple-pipeline", "workbench_cli.py"), "--root", s.workbenchRoot())
	command.Dir = s.config.RepoRoot
	command.Stdin = bytes.NewReader(input)
	configureProcess(command)
	output, runErr := command.Output()
	var envelope struct {
		OK    bool            `json:"ok"`
		Error string          `json:"error"`
		Data  json.RawMessage `json:"data"`
	}
	if json.Unmarshal(output, &envelope) != nil {
		return errors.New("workbench_storage_unavailable")
	}
	if !envelope.OK {
		if envelope.Error == "" {
			return errors.New("workbench_storage_unavailable")
		}
		return errors.New(envelope.Error)
	}
	if runErr != nil {
		return errors.New("workbench_storage_unavailable")
	}
	if result != nil {
		return json.Unmarshal(envelope.Data, result)
	}
	return nil
}

func (s *Server) initializeWorkbench(ctx context.Context) error {
	settings, _ := s.registerSettings()
	forge := map[string]any{"api": "http://127.0.0.1:50100", "locale": "en-US", "timeZone": "America/New_York"}
	for _, key := range []string{"api", "workspaceId", "projectId", "locale", "timeZone", "token"} {
		if value, ok := settings.Roxy[key]; ok {
			forge[key] = value
		}
	}
	if token := os.Getenv("ROXY_TOKEN"); token != "" {
		forge["token"] = token
	}
	profile := map[string]any{
		"registration":   map[string]any{"browser_mode": "forge", "account_country": "US", "captcha_solver": "yes", "page_locale": "en-US", "egress_mode": "roxy", "local_browser_proxy": settings.Resources.LocalBrowserProxy},
		"forge":          forge,
		"resources":      map[string]any{"credentialFile": settings.Resources.CredentialFile, "heroKey": smsKey("hero"), "captchaKey": os.Getenv("YESCAPTCHA_KEY")},
		"phoneCountries": []any{}, "mailWarehouses": []int{},
		"backup": map[string]int{"retention": 2, "intervalMinutes": 60},
	}
	return s.workbenchCall(ctx, map[string]any{"operation": "initialize", "profile": profile}, nil)
}

func (s *Server) syncWorkbenchAccounts(ctx context.Context) error {
	if s.registryNote != "" {
		return errors.New("registry_unavailable_requires_review")
	}
	s.accountsMu.Lock()
	accounts := append([]*Account(nil), s.accounts...)
	s.accountsMu.Unlock()
	rows := make([]map[string]any, 0, len(accounts))
	for _, account := range accounts {
		if account.AppleID == "" {
			continue
		}
		metadata := map[string]any{"name": account.Name}
		status := s.accountStatus(account)
		activation := "needs_review"
		if acceptedCheckpointReady(account.Dir, account.AppleID) {
			activation = "activated"
		} else if status.State == "failed" {
			activation = "failed"
		} else if status.State == "" || status.State == "stopped" {
			activation = "inactive"
		}
		metadata["activationResult"] = activation
		metadata["accountState"] = "normal"
		if status.Protected {
			metadata["accountState"] = "disabled"
		}
		family, _, _ := readFamilyCache(account)
		role := "none"
		if family != nil && family.Organizer {
			role = "organizer"
		} else if family != nil && family.Member {
			role = "member"
		}
		if family != nil {
			metadata["familyRole"] = role
		}
		password, region := "", ""
		var device struct{ SerialNumber string }
		if readRegisterJSON(filepath.Join(account.Dir, "device.json"), &device) == nil && device.SerialNumber != "" {
			metadata["deviceName"] = "设备 " + device.SerialNumber
		}
		var origin struct {
			JobID string `json:"job_id"`
		}
		folder := account.Dir
		if readRegisterJSON(filepath.Join(account.Dir, "registration-origin.json"), &origin) == nil && registerIDPattern.MatchString(origin.JobID) {
			folder = s.registerFolder(origin.JobID)
			if relative, err := filepath.Rel(filepath.Join(s.workbenchRoot(), "assets", "accounts"), account.Dir); err == nil && relative != ".." && !strings.HasPrefix(relative, ".."+string(filepath.Separator)) && !filepath.IsAbs(relative) {
				// A restored account reads its captured receipt, never a newer
				// leftover job directory from the state being rolled back.
				folder = filepath.Join(s.workbenchRoot(), "assets", "executors", origin.JobID)
			}
			metadata["registrationTask"] = origin.JobID
		}
		var input struct {
			Email         string `json:"email"`
			Password      string `json:"password"`
			Region        string `json:"account_country"`
			BrowserMode   string `json:"browser_mode"`
			Method        string `json:"registration_method"`
			Egress        string `json:"egress_mode"`
			Proxy         string `json:"local_browser_proxy"`
			ProxySnapshot struct {
				Name       string  `json:"name"`
				Exit       string  `json:"observedExit"`
				ObservedAt float64 `json:"observedAt"`
			} `json:"workbench_proxy"`
			SMS struct {
				Phone      string `json:"phone"`
				FullPhone  string `json:"full_phone"`
				Country    string `json:"phonecc"`
				Activation string `json:"activation"`
				Provider   string `json:"provider"`
			} `json:"sms"`
		}
		if readRegisterJSON(filepath.Join(folder, "input.json"), &input) == nil && strings.EqualFold(input.Email, account.AppleID) {
			password, region = input.Password, input.Region
			metadata["phone"], metadata["phoneCountry"] = input.SMS.Phone, input.SMS.Country
			if input.SMS.FullPhone != "" {
				metadata["phone"] = input.SMS.FullPhone
			}
			metadata["phoneOrder"], metadata["phoneProvider"] = input.SMS.Activation, input.SMS.Provider
			metadata["browserMode"], metadata["registrationProxy"] = input.BrowserMode, input.Proxy
			metadata["registrationMethod"] = input.Method
			if input.Method == "" {
				metadata["registrationMethod"] = "browser"
			}
			metadata["registrationEgress"] = input.Egress
			if input.ProxySnapshot.Name != "" {
				metadata["registrationProxy"] = input.ProxySnapshot.Name
			}
			if input.ProxySnapshot.Exit != "" {
				metadata["observedExit"], metadata["proxyObservedAt"] = input.ProxySnapshot.Exit, input.ProxySnapshot.ObservedAt
			}
		}
		if password == "" && s.mailBridgeEligible(account) {
			var credentials control.BridgeCredentials
			if s.callFor(ctx, account.Dir, "/bridge-credentials", struct{}{}, &credentials) == nil && strings.EqualFold(credentials.AppleID, account.AppleID) {
				password = credentials.Password
			}
		}
		if region == "" {
			var family registrationFamilyReady
			if readRegisterJSON(filepath.Join(account.Dir, "family-ready.json"), &family) == nil && family.Account == account.ID && (family.Region == "US" || family.Region == "CN") {
				region = family.Region
			} else if plans, _ := readStorageCache(account, planCacheFile); plans != nil && plans.Plans != nil {
				if value := plans.Plans.Region; len(value) == 2 {
					region = strings.ToUpper(value)
				}
			}
		}
		created, _ := time.Parse(time.RFC3339, account.CreatedAt)
		row := map[string]any{"id": account.ID, "email": account.AppleID, "password": password, "region": region, "device_dir": account.Dir, "metadata": metadata}
		if !created.IsZero() {
			row["created_at"] = created.Unix()
		}
		rows = append(rows, row)
	}
	return s.workbenchCall(ctx, map[string]any{"operation": "import_accounts", "accounts": rows}, nil)
}

func (s *Server) serveWorkbench(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 75*time.Second)
	defer cancel()
	if err := s.initializeWorkbench(ctx); err != nil {
		workbenchError(w, err)
		return
	}
	path := strings.TrimPrefix(r.URL.Path, "/api/workbench/")
	if path == "proxies" || path == "subscriptions" || path == "subscriptions/remove" {
		s.serveWorkbenchProxy(w, r, ctx, path)
		return
	}
	var request map[string]any
	switch {
	case path == "family-preview" && r.Method == "POST":
		var body familyPreviewInput
		if !readJSON(w, r, &body) {
			return
		}
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		result, err := s.previewFamily(ctx, body)
		if err != nil {
			workbenchError(w, err)
			return
		}
		json.NewEncoder(w).Encode(result)
		return
	case path == "capabilities" && r.Method == "GET":
		json.NewEncoder(w).Encode(map[string]any{
			"registrationEngine": "forge", "registrationEngines": []string{"forge", "chrome"},
			"registrationDefault": "forge", "browserModes": []string{"forge", "local"}, "automaticActivation": true,
			"concurrencyMin": 1, "concurrencyMax": 4, "concurrencyDefault": 1,
			"registrationRegions": []string{"US"},
			"family": map[string]any{"specifiedRegions": []string{"US", "CN"}, "batchSize": 6,
				"automaticCandidateRegions": []string{"US"}, "cnOrganizerSync": true,
				"cnSubscriptionPayment": "confirmation_required", "preview": "cached_read_only"},
		})
		return
	case path == "forwarding" && r.Method == "GET":
		request = map[string]any{"operation": "forward_catalog"}
	case path == "forwarding" && r.Method == "POST":
		var body struct {
			RequestKey string   `json:"requestKey"`
			Accounts   []string `json:"accounts"`
			Provider   string   `json:"provider"`
			Selector   string   `json:"selector"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		request = map[string]any{"operation": "forward_start", "requestKey": body.RequestKey, "accounts": body.Accounts, "provider": body.Provider, "selector": body.Selector}
	case path == "release-protection" && r.Method == "POST":
		var body struct {
			Account   string `json:"account"`
			Confirmed bool   `json:"confirmed"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		account := s.lookup(body.Account)
		if body.Account == "" || account == nil {
			workbenchError(w, errors.New("account_not_found"))
			return
		}
		if !body.Confirmed {
			workbenchError(w, errors.New("recovery_confirmation_required"))
			return
		}
		if err := accountguard.Release(account.Dir, true); err != nil {
			workbenchError(w, errors.New("protection_release_failed"))
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]bool{"ok": true})
		return
	case path == "billing" && r.Method == "GET":
		request = map[string]any{"operation": "billing_summary"}
	case path == "billing" && r.Method == "POST":
		var body struct {
			Profiles string `json:"profiles"`
		}
		if !readJSONLimit(w, r, &body, 256<<10) {
			return
		}
		request = map[string]any{"operation": "billing_import", "profiles": body.Profiles}
	case path == "family-auto" && r.Method == "GET":
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		request = map[string]any{"operation": "family_auto_summary"}
	case path == "family-auto" && r.Method == "POST":
		var body struct {
			RequestKey string `json:"requestKey"`
			Groups     int    `json:"groups"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		if !s.config.AllowSubscription {
			workbenchError(w, errors.New("subscription_disabled"))
			return
		}
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		request = map[string]any{"operation": "family_auto_start", "requestKey": body.RequestKey, "groups": body.Groups}
	case path == "gifts" && r.Method == "GET":
		request = map[string]any{"operation": "gift_cards"}
	case path == "gifts" && r.Method == "POST":
		var body struct {
			Codes string `json:"codes"`
		}
		if !readJSONLimit(w, r, &body, 128<<10) {
			return
		}
		request = map[string]any{"operation": "gift_import", "codes": body.Codes}
	case path == "handoffs" && r.Method == "POST":
		var body struct {
			RequestKey string   `json:"requestKey"`
			Accounts   []string `json:"accounts"`
		}
		if !readJSONLimit(w, r, &body, 1<<20) {
			return
		}
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		request = map[string]any{"operation": "handoff_authorize", "requestKey": body.RequestKey, "accounts": body.Accounts}
	case path == "handoffs" && r.Method == "GET":
		request = map[string]any{"operation": "handoffs"}
	case path == "profile" && r.Method == "GET":
		request = map[string]any{"operation": "profile"}
	case path == "profile" && r.Method == "POST":
		var body struct {
			Profile map[string]any `json:"profile"`
		}
		if !readJSONLimit(w, r, &body, 256<<10) {
			return
		}
		registration, _ := body.Profile["registration"].(map[string]any)
		proxy, _ := registration["local_browser_proxy"].(string)
		if proxy != "" && !validLocalBrowserProxy(proxy) {
			workbenchError(w, errors.New("local_browser_proxy_invalid"))
			return
		}
		request = map[string]any{"operation": "save_profile", "profile": body.Profile}
	case path == "catalog" && r.Method == "POST":
		var body map[string]any
		if !readJSON(w, r, &body) {
			return
		}
		request = map[string]any{"operation": "catalog", "query": body}
	case path == "batches" && r.Method == "GET":
		request = map[string]any{"operation": "batches"}
	case path == "families" && r.Method == "GET":
		request = map[string]any{"operation": "families"}
	case path == "account" && r.Method == "GET":
		id := r.URL.Query().Get("id")
		if id == "" || s.lookup(id) == nil {
			workbenchError(w, errors.New("account_not_found"))
			return
		}
		request = map[string]any{"operation": "account_details", "id": id}
	case path == "backups" && r.Method == "GET":
		request = map[string]any{"operation": "backup_status"}
	case path == "backups" && r.Method == "POST":
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		if err := privatefs.EnsureDir(filepath.Join(s.config.Dir, "workbench-backups")); err != nil {
			workbenchError(w, errors.New("backup_directory_unavailable"))
			return
		}
		request = map[string]any{"operation": "backup", "panelRoot": s.registerRoot()}
	case path == "batches" && r.Method == "POST":
		if s.registryNote != "" {
			workbenchError(w, errors.New("registry_unavailable_requires_review"))
			return
		}
		var body struct {
			RequestKey             string            `json:"requestKey"`
			Kind                   string            `json:"kind"`
			Count                  int               `json:"count"`
			Accounts               []string          `json:"accounts"`
			ProxyNodeID            *string           `json:"proxyNodeId"`
			ForwardAfterActivation *bool             `json:"forwardAfterActivation"`
			Concurrency            *int              `json:"concurrency"`
			BrowserMode            *string           `json:"browserMode"`
			PhoneCountries         *[]map[string]any `json:"phoneCountries"`
			MailWarehouses         *[]int            `json:"mailWarehouses"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		if body.Kind == "create" && !s.config.AllowPurchase {
			workbenchError(w, errors.New("purchase_disabled"))
			return
		}
		if body.Kind != "create" && body.Kind != "proxy_check" {
			if err := s.syncWorkbenchAccounts(ctx); err != nil {
				workbenchError(w, err)
				return
			}
			for _, id := range body.Accounts {
				if s.lookup(id) == nil {
					workbenchError(w, errors.New("account_not_found"))
					return
				}
			}
		}
		request = map[string]any{"operation": "create_batch", "requestKey": body.RequestKey, "kind": body.Kind, "count": body.Count, "accounts": body.Accounts}
		if body.Concurrency != nil {
			request["concurrency"] = *body.Concurrency
		}
		if body.BrowserMode != nil {
			request["browserMode"] = *body.BrowserMode
		}
		if body.PhoneCountries != nil {
			request["phoneCountries"] = *body.PhoneCountries
		}
		if body.MailWarehouses != nil {
			request["mailWarehouses"] = *body.MailWarehouses
		}
		if body.ForwardAfterActivation != nil {
			request["forwardAfterActivation"] = *body.ForwardAfterActivation
		}
		if body.ProxyNodeID != nil {
			request["proxyNodeId"] = *body.ProxyNodeID
		}
	case path == "accounts" && r.Method == "GET":
		if err := s.syncWorkbenchAccounts(ctx); err != nil {
			workbenchError(w, err)
			return
		}
		// A failed pre-migration backup leaves JSON authoritative. Account
		// inspection remains available; maintenance reports the backup failure.
		_ = s.migrateWorkbenchRegistry(ctx)
		if r.URL.Query().Has("page") {
			query := map[string]any{}
			for _, key := range []string{"page", "size", "q", "region", "activation", "family", "handoff", "accountState", "from", "to"} {
				if value := r.URL.Query().Get(key); value != "" {
					query[key] = value
				}
			}
			query["ids"] = r.URL.Query().Get("ids") == "1"
			var result struct {
				Items []map[string]any `json:"items,omitempty"`
				IDs   []string         `json:"ids,omitempty"`
				Page  int              `json:"page"`
				Size  int              `json:"size"`
				Total int              `json:"total"`
				Pages int              `json:"pages"`
			}
			if err := s.workbenchCall(ctx, map[string]any{"operation": "account_page", "query": query}, &result); err != nil {
				workbenchError(w, err)
				return
			}
			s.decorateWorkbenchAccounts(result.Items)
			json.NewEncoder(w).Encode(result)
			return
		}
		var rows []map[string]any
		if err := s.workbenchCall(ctx, map[string]any{"operation": "accounts"}, &rows); err != nil {
			workbenchError(w, err)
			return
		}
		s.decorateWorkbenchAccounts(rows)
		json.NewEncoder(w).Encode(rows)
		return
	case (path == "stop" || path == "retry" || path == "continue") && r.Method == "POST":
		var body struct {
			ID string `json:"id"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		request = map[string]any{"operation": path, "id": body.ID}
	default:
		http.NotFound(w, r)
		return
	}
	var result any
	if err := s.workbenchCall(ctx, request, &result); err != nil {
		workbenchError(w, err)
		return
	}
	json.NewEncoder(w).Encode(result)
}

func (s *Server) decorateWorkbenchAccounts(rows []map[string]any) {
	for _, row := range rows {
		id, _ := row["id"].(string)
		if account := s.lookup(id); account != nil {
			row["status"] = s.accountStatus(account)
			row["activated"] = acceptedCheckpointReady(account.Dir, account.AppleID)
			family, checked, stale := readFamilyCache(account)
			row["family"], row["familyCheckedAt"], row["familyStale"] = family, checked, stale
			row["production"] = s.productionAccount(account)
		}
	}
}

func workbenchError(w http.ResponseWriter, err error) {
	w.WriteHeader(http.StatusConflict)
	json.NewEncoder(w).Encode(map[string]any{"ok": false, "reason": err.Error()})
}

type workbenchTask struct {
	RunnerSlot int            `json:"runner_slot"`
	ID         string         `json:"id"`
	Attempt    string         `json:"attempt_id"`
	Account    string         `json:"account_id"`
	Kind       string         `json:"kind"`
	Executor   string         `json:"executor_id"`
	Snapshot   map[string]any `json:"snapshot"`
}

func (s *Server) finishWorkbench(ctx context.Context, task workbenchTask, state, stage, reason string, retryable bool) {
	_ = s.workbenchCall(ctx, map[string]any{"operation": "finish", "id": task.ID, "attempt": task.Attempt, "state": state, "stage": stage, "reason": reason, "retryable": retryable}, nil)
}

func (s *Server) maintainWorkbench(ctx context.Context) {
	active := 0
	completed := make(chan struct{}, 4)
	var unlock func()
	var backupChecked time.Time
	var handoffChecked time.Time
	defer func() {
		if unlock != nil {
			unlock()
		}
	}()
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-completed:
			active--
		case <-ticker.C:
		}
		if _, err := os.Stat(filepath.Join(s.workbenchRoot(), "workbench.sqlite3")); err != nil {
			continue
		}
		if s.registryNote != "" {
			continue
		}
		if unlock == nil {
			var err error
			unlock, err = lockWorkbenchScheduler(filepath.Join(s.config.Dir, ".workbench-scheduler.lock"))
			if err != nil {
				continue
			}
		}
		var recovery struct {
			Busy bool `json:"busy"`
		}
		if active == 0 {
			if err := s.workbenchCall(ctx, map[string]any{"operation": "recover"}, &recovery); err != nil || recovery.Busy {
				continue
			}
		}
		if time.Since(handoffChecked) >= 15*time.Second {
			handoffChecked = time.Now()
			_ = s.workbenchCall(ctx, map[string]any{"operation": "automatic_recovery"}, nil)
			_ = s.workbenchCall(ctx, map[string]any{"operation": "handoff_reconcile"}, nil)
			_ = s.workbenchCall(ctx, map[string]any{"operation": "forward_automatic"}, nil)
		}
		if active == 0 && time.Since(backupChecked) >= time.Minute {
			backupChecked = time.Now()
			s.maintainWorkbenchBackup(ctx)
		}
		var task workbenchTask
		if active >= 4 {
			continue
		}
		if err := s.workbenchCall(ctx, map[string]any{"operation": "claim", "panelRoot": s.registerRoot()}, &task); err != nil || task.ID == "" {
			continue
		}
		active++
		s.trackRunner(func() {
			s.executeWorkbenchTask(ctx, task)
			completed <- struct{}{}
		})
	}
}

func (s *Server) maintainWorkbenchBackup(parent context.Context) {
	ctx, cancel := context.WithTimeout(parent, 2*time.Minute)
	defer cancel()
	var status struct {
		Backups []struct {
			Created float64 `json:"createdAt"`
		} `json:"backups"`
	}
	if s.workbenchCall(ctx, map[string]any{"operation": "backup_status"}, &status) != nil {
		return
	}
	if len(status.Backups) > 0 && time.Since(time.Unix(int64(status.Backups[0].Created), 0)) < time.Hour {
		return
	}
	if privatefs.EnsureDir(filepath.Join(s.config.Dir, "workbench-backups")) != nil || s.syncWorkbenchAccounts(ctx) != nil {
		return
	}
	if s.migrateWorkbenchRegistry(ctx) != nil {
		return
	}
	_ = s.workbenchCall(ctx, map[string]any{"operation": "backup", "panelRoot": s.registerRoot()}, nil)
}

func (s *Server) executeWorkbenchTask(ctx context.Context, task workbenchTask) {
	if account := s.lookup(task.Account); task.Account != "" && account != nil && s.accountStatus(account).Protected {
		s.finishWorkbench(ctx, task, "failed", task.Kind, "account_protected", false)
		return
	}
	if task.Kind == "proxy_check" {
		s.executeWorkbenchProxyCheck(ctx, task)
		return
	}
	if task.Kind == "forward" {
		s.executeWorkbenchForward(ctx, task)
		return
	}
	if task.Kind == "family" {
		if task.Account == "" && task.Snapshot["_familyAuto"] != nil {
			s.executeWorkbenchFamilyAuto(ctx, task)
			return
		}
		s.executeWorkbenchFamily(ctx, task)
		return
	}
	if task.Kind == "activate" {
		s.executeWorkbenchActivation(ctx, task)
		return
	}
	if task.Kind == "verify" {
		account := s.lookup(task.Account)
		if account == nil {
			s.finishWorkbench(ctx, task, "failed", "verify", "account_not_found", false)
			return
		}
		live := s.workbenchStorageRead(ctx, account)
		cacheSafeActionResult(account, &live)
		if live.OK {
			family := s.workbenchFamilyRead(ctx, account)
			cacheSafeActionResult(account, &family)
		}
		if live.OK && live.Storage != nil && acceptedCheckpointReady(account.Dir, account.AppleID) {
			s.finishWorkbench(ctx, task, "succeeded", "verify", "online_confirmed", false)
		} else {
			reason := "account_check_failed"
			if s.accountStatus(account).Protected {
				reason = "account_protected"
			}
			s.finishWorkbench(ctx, task, "failed", "verify", reason, false)
		}
		return
	}
	if task.Kind != "create" {
		s.finishWorkbench(ctx, task, "needs_review", task.Kind, "executor_not_connected", false)
		return
	}
	if !s.config.AllowPurchase {
		s.finishWorkbench(ctx, task, "failed", "preflight", "purchase_disabled", false)
		return
	}
	for _, file := range []string{s.config.Worker, filepath.Join(s.config.RepoRoot, "bin", "login.exe"), filepath.Join(s.config.RepoRoot, "bin", "appleweb.exe"), filepath.Join(s.config.RepoRoot, "bin", "trusted-device.exe")} {
		if info, err := os.Stat(file); err != nil || !info.Mode().IsRegular() {
			s.finishWorkbench(ctx, task, "failed", "preflight", "activation_program_missing", true)
			return
		}
	}
	if check := s.activationRuntimeCheck(); !check.OK {
		s.finishWorkbench(ctx, task, "failed", "preflight", "activation_runtime_unavailable", true)
		return
	}
	if _, err := exec.LookPath("node"); err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "node_unavailable", true)
		return
	}
	if _, err := os.Stat(filepath.Join(s.config.RepoRoot, ".tools", "js", "node_modules", "playwright-core")); err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "browser_runtime_unavailable", true)
		return
	}
	registration, _ := task.Snapshot["registration"].(map[string]any)
	if registration["browser_mode"] != "forge" && !workbenchChromeAvailable() {
		s.finishWorkbench(ctx, task, "failed", "preflight", "chrome_unavailable", true)
		return
	}
	identity, err := newRegistrationIdentity(time.Now())
	if err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "identity_unavailable", true)
		return
	}
	password, err := generateRegistrationPassword(rand.Reader)
	if err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "password_generation_failed", true)
		return
	}
	random := make([]byte, 8)
	if _, err = rand.Read(random); err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "identity_unavailable", true)
		return
	}
	executor := "reg-" + time.Now().Format("20060102") + "-" + hex.EncodeToString(random)
	resources, _ := task.Snapshot["resources"].(map[string]any)
	seed := map[string]any{"executor": executor, "first": identity.First, "last": identity.Last, "birthday": identity.Birthday, "password": password, "captchaKey": resources["captchaKey"]}
	body := map[string]any{"task": task, "seed": seed, "allowPurchase": true,
		"bridge": map[string]string{"url": s.URL() + "/api/register/" + executor + "/handoff", "token": s.token}}
	data, err := json.Marshal(body)
	if err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "task_input_invalid", false)
		return
	}
	python := s.config.Python
	if python == "" {
		python = "python"
	}
	command := exec.Command(python, filepath.Join(s.config.RepoRoot, "tools", "apple-pipeline", "workbench_runner.py"), "--root", s.workbenchRoot(), "--panel-root", s.registerRoot())
	command.Dir = s.config.RepoRoot
	command.Stdin = bytes.NewReader(data)
	configureProcess(command)
	if err := command.Start(); err != nil {
		s.finishWorkbench(ctx, task, "failed", "preflight", "executor_start_failed", true)
		return
	}
	done := make(chan error, 1)
	s.trackRunner(func() { done <- command.Wait() })
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return // Owned child records its result; do not replay it after restart.
		case <-done:
			// The runner normally finished the attempt itself. A crash stays uncertain.
			s.finishWorkbench(ctx, task, "needs_review", "execution", "executor_interrupted_requires_readback", false)
			_ = s.syncWorkbenchAccounts(ctx)
			return
		case <-ticker.C:
			var rows []struct {
				ID       string `json:"id"`
				Executor string `json:"executor_id"`
			}
			if s.workbenchCall(ctx, map[string]any{"operation": "running"}, &rows) != nil {
				continue
			}
			for _, row := range rows {
				if row.ID != task.ID || !registerIDPattern.MatchString(row.Executor) {
					continue
				}
				var receipt pipelineReceipt
				if readRegisterJSON(filepath.Join(s.registerFolder(row.Executor), "result.json"), &receipt) == nil {
					_ = s.workbenchCall(ctx, map[string]any{"operation": "progress", "id": task.ID, "attempt": task.Attempt, "stage": receipt.Stage, "reason": receipt.Reason}, nil)
				}
			}
		}
	}
}

func workbenchChromeAvailable() bool {
	for _, env := range []string{"PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"} {
		if root := os.Getenv(env); root != "" {
			if info, err := os.Stat(filepath.Join(root, "Google", "Chrome", "Application", "chrome.exe")); err == nil && info.Mode().IsRegular() {
				return true
			}
		}
	}
	if info, err := os.Stat("/opt/google/chrome/chrome"); err == nil && info.Mode().IsRegular() {
		return true
	}
	return false
}

func (s *Server) executeWorkbenchProxyCheck(ctx context.Context, task workbenchTask) {
	python := s.config.Python
	if python == "" {
		python = "python"
	}
	data, _ := json.Marshal(map[string]any{"task": task, "allowPurchase": false})
	command := exec.Command(python, filepath.Join(s.config.RepoRoot, "tools", "apple-pipeline", "workbench_runner.py"), "--root", s.workbenchRoot(), "--panel-root", s.registerRoot())
	command.Dir = s.config.RepoRoot
	command.Stdin = bytes.NewReader(data)
	configureProcess(command)
	if err := command.Run(); err != nil {
		s.finishWorkbench(ctx, task, "needs_review", "proxy_check", "proxy_check_interrupted", false)
	}
}
