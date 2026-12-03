package dashboard

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/Laky-64/appleservices/internal/privatefs"
)

// The panel supervises the existing pipeline. Credentials stay in private files;
// neither subprocess output nor upstream responses are sent to the browser.
type registerRequest struct {
	mailOrder          *otpGmailOrder
	Family             registrationFamily `json:"family"`
	Automatic          bool               `json:"automatic"`
	Email              string             `json:"email"`
	Password           string             `json:"password"`
	Phone              string             `json:"phone"`
	PhoneCC            string             `json:"phonecc"`
	Platform           string             `json:"platform"`
	RegistrationMethod string             `json:"registrationMethod,omitempty"`
	BrowserMode        string             `json:"browserMode,omitempty"`
	PageLocale         string             `json:"pageLocale,omitempty"`
	Activation         string             `json:"activation"`
	ExpiresAt          time.Time          `json:"expiresAt"`
	AcceptTerms        bool               `json:"acceptTerms"`
	CaptchaProvider    string             `json:"captchaProvider"`
	RetryOf            string             `json:"retryOf,omitempty"`
	Egress             struct {
		Mode      string `json:"mode"`
		ProxyPort int    `json:"proxyPort"`
	} `json:"egress"`
}

type registerSettings struct {
	Roxy           map[string]any            `json:"roxy"`
	CodePoolConfig string                    `json:"codePoolConfig"`
	Purchase       purchasePolicy            `json:"purchase"`
	Resources      resourceSettings          `json:"resources"`
	ProxyProfiles  map[string]map[string]any `json:"proxyProfiles"`
}

type registerMeta struct {
	StartedAt  time.Time  `json:"startedAt"`
	FinishedAt *time.Time `json:"finishedAt,omitempty"`
	ExitCode   *int       `json:"exitCode"`
	Imported   bool       `json:"imported"`
}

type pipelineReceipt struct {
	Stage                string           `json:"stage"`
	Status               string           `json:"status"`
	Reason               string           `json:"reason"`
	Active               bool             `json:"active"`
	HeartbeatAt          time.Time        `json:"heartbeat_at"`
	HeartbeatDeadline    time.Time        `json:"heartbeat_deadline"`
	HandoffComplete      bool             `json:"handoff_complete"`
	FamilyComplete       bool             `json:"family_complete"`
	Spend                *purchaseSummary `json:"spend"`
	AccountCreated       bool             `json:"account_created"`
	RegistrationStarted  bool             `json:"registration_started"`
	CreationRejected     bool             `json:"creation_rejected"`
	RegistrationAccepted bool             `json:"registration_accepted"`
	RefundPending        bool             `json:"refund_pending"`
	RefundDeferred       bool             `json:"refund_deferred"`
	RefundConfirmed      bool             `json:"refund_confirmed"`
	CleanupPending       bool             `json:"cleanup_pending"`
	CooldownUntil        *time.Time       `json:"cooldown_until"`
}

var registerIDPattern = regexp.MustCompile(`^reg-[0-9]{8}-[a-f0-9]{16}$`)
var registerEmailPattern = regexp.MustCompile(`^[^\s@]+@[^\s@]+\.[^\s@]+$`)
var registerPhonePattern = regexp.MustCompile(`^[0-9]{5,15}$`)
var activationPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,100}$`)
var registrationOTPPattern = regexp.MustCompile(`^[0-9]{6}$`)
var registrationRatePattern = regexp.MustCompile(`tooManyCodesSent["'\s:=]+true|ec=-22981|(?:HTTP|status)["'\s:=]+423`)
var registerMessages = map[string]string{
	"mailbox_purchase_pending":               "正在购买邮箱；取得并保存订单后才会购买号码。",
	"mailbox_stock_unavailable":              "邮箱库存不足，尚未购买号码；稍后继续原任务，不自动切换仓库。",
	"mailbox_price_exceeded":                 "邮箱报价超过任务预算，未购买邮箱或号码。",
	"mailbox_balance_insufficient":           "邮箱余额不足，尚未购买号码。",
	"mailbox_order_pending":                  "邮箱订单仍在分配中；继续原任务时查询原订单，不重新购买。",
	"mailbox_order_not_ready":                "原邮箱订单不可用于注册，已保留回执；请核实，未购买号码。",
	"mailbox_purchase_requires_readback":     "邮箱购买结果待核实；请继续原任务查询，不能另开任务重复购买。",
	"mailbox_purchase_policy_invalid":        "首次购邮配置无效，未启动注册。",
	"registration_input_invalid":             "本地创建参数未通过检查，尚未提交注册；保留原号码，修正后继续原任务。",
	"invalid_browser_mode":                   "浏览器方式无效，请核对当前任务。",
	"local_browser_proxy_invalid":            "本机 Chrome 代理配置无效，请核对已保存的地址和端口。",
	"gsa_account_repair_required":            "请在 Apple 官方账户页面或受信任设备上完成提示的账号设置。",
	"apple_sms_verify_precondition_failed":   "Apple 未接受本次短信验证（HTTP 412），请到官方账户页面核对提示。",
	"server_rejected_34607001":               "Apple 拒绝本次注册校验（-34607001），任务已停止并保留回执。",
	"browser_preflight_failed":               "浏览器出口国家、语言或时区预检未通过，请检查 Forge 与代理配置。",
	"registration_rejected":                  "注册表单被明确拒绝，请查看截图。",
	"registration_page_load_failed":          "页面加载失败：首次加载超时或连接失败，尚未提交注册；保留原资源，修复后继续原任务。",
	"registration_execution_failed":          "浏览器注册执行失败，尚未提交注册；请检查浏览器和任务配置。",
	"code_rate_limited":                      "Apple 限制验证码请求，已停止并进入冷却。",
	"web_login_unconfirmed":                  "网页登录未得到成功确认，请先核实状态。",
	"gsa_login_unconfirmed":                  "账户验证未得到成功确认，请先核实状态。",
	"awaiting_sms":                           "正在等待平台返回新的短信验证码。",
	"awaiting_registration_code":             "正在原页面等待邮箱或短信验证码。",
	"activation_expired":                     "号码已到期，不能继续发送验证码。",
	"account_exists_activation_expired":      "密码认证已确认账号存在，但号码已到期。",
	"expired_activation_account_unconfirmed": "号码已到期，账号是否建成尚未确认。",
	"device_registration_unconfirmed":        "设备登记尚未得到确认。",
	"session_validation_failed":              "网页会话验证失败，已保留本地会话。",
	"code_request_budget_exhausted":          "本号码的登录发码预算已用完。",
	"interrupted_requires_readback":          "任务进程已中断，请核实状态后再处理。",
	"stage_timeout":                          "当前阶段超时，结果需要核实。",
	"browser_create_rejected":                "Forge 拒绝创建浏览器，请检查本地配置。",
	"browser_open_rejected":                  "Forge 拒绝打开浏览器，请检查本地服务。",
	"transport_result_unknown":               "服务请求未取得确认，不能自动重放。",
	"purchase_disabled":                      "真实购号开关未开启。",
	"purchase_price_required":                "购号价格尚未配置，已停止购买。",
	"purchase_requires_readback":             "购号结果未知，需要核实原订单，不能重新购买。",
	"purchase_receipt_requires_review":       "购号回执不符合价格、币种或有效期约束，请核实订单。",
	"purchase_budget_exhausted":              "已达到配置的账号预算，停止购买。",
	"account_number_limit":                   "已达到单账号两次购号上限，请核实。",
	"number_unavailable":                     "主备平台均未取得可用号码。",
	"panel_handoff_unconfirmed":              "面板激活操作结果未确认，请核实原账号。",
	"panel_worker_failed":                    "面板登录后台已停止，请查看该账号状态。",
	"panel_online_unconfirmed":               "激活已完成，但后台在线状态尚未确认。",
	"panel_handoff_requires_readback":        "面板操作结果未知，已停止重复调用，请核实该账号。",
	"panel_start_preflight_failed":           "激活连接预检失败，尚未启动账号登录；修复对应路由后可继续原账号。",
	"panel_activation_unconfirmed":           "登录验证已完成，但后台激活未完成；已保留当前账号会话，请检查激活阶段。",
	"panel_activation_nac_failed":            "NAC 获取失败；已固定 IPv4 并用尽证书读取重试，保留原账号，请检查网络。",
	"panel_activation_unauthorized":          "重新鉴权后 Apple 仍拒绝激活授权，已停止自动重登；原账号和诊断已保留。",
	"panel_activation_delegate_refused":      "Apple 激活接口明确拒绝本次请求，已保留原账号和拒绝记录。",
	"panel_activation_terms_failed":          "iCloud 条款尚未确认，已保留原账号，未重复提交条款。",
	"panel_activation_runtime_failed":        "本机激活运行时不可用，请检查依赖；未重新注册或购买资源。",
	"panel_fresh_login_required":             "首次激活尚未确认，需要重新鉴权；不会直接复用上次失败的会话。",
	"panel_fresh_login_started":              "正在为原账号重新鉴权并激活，最多自动恢复一次。",
	"panel_activation_recovery_exhausted":    "原账号已完成一次重新鉴权重跑，仍未确认激活；已停止重复登录，保留具体失败记录。",
	"panel_worker_start_unconfirmed":         "新后台尚未确认就绪，已忽略旧进程状态；请核实原任务，勿重复启动。",
	"panel_activation_plan_unconfirmed":      "未能读取当前条款版本，未提交激活。",
	"panel_login_unconfirmed":                "面板登录未取得成功确认，请核实账号后台。",
	"panel_keepalive_unconfirmed":            "面板激活后尚未确认后台在线，请核实。",
	"registration_requires_readback":         "注册提交结果未确认，不能重建账号或重新购买号码。",
	"followup_sms_requires_readback":         "供应商未确认可接收后续短信，已停止登录发码。",
	"number_cannot_receive_followup":         "该号码不支持后续短信，不能完成注册后的登录验证。",
	"sms_provider_key_missing":               "服务端缺少对应接码平台的环境变量密钥。",
	"number_purchase_rejected":               "接码平台明确拒绝购买，请检查平台状态。",
	"purchase_budget_invalid":                "购号预算或币种配置无效，未购买号码。",
	"purchase_country_not_allowed":           "该国家不在自动购号范围内。",
	"subscription_payment_required":          "母号已激活，等待在场完成国区 50GB 付款；成功后续跑将关闭自动续费并开启家庭共享。",
	"subscription_renewal_unconfirmed":       "尚未核实关闭自动续费，家庭流程已停止。",
	"subscription_disabled":                  "自动订阅未开启，未提交购买。",
	"subscription_offer_unsupported":         "报价不符合现有 50GB 月付限定，未提交购买。",
	"subscription_auth_required":             "Apple Store 独立认证未完成，需要核实，未自动重复认证或购买。",
	"subscription_readback_required":         "订阅或付费容量未确认，请先核实账单和容量，不能重复购买。",
	"family_consent_required":                "请先确认子号入组授权。",
	"family_job_save_failed":                 "后台入组任务未能保存，请检查本机目录。",
	"family_credentials_required":            "请带密码重新连接母号和子号后继续；密码仅保留在后台内存。",
	"family_binding_invalid":                 "账号与所选母号的家庭关系不符合要求，请核实。",
	"family_readback_required":               "家庭操作或共享储存未得到完整确认，请核实原操作。",
	"family_organizer_not_ready":             "母号尚未完成建组和储存共享。",
	"family_auth_transport_failed":           "成员登录连接中断，尚未提交加入请求。",
	"family_waiting_for_member_recovery":     "等待成员登录连接恢复，尚未发起加入。",
	"family_full":                            "家庭可用名额不足，已停止添加成员。",
	"family_role_mismatch":                   "任务用途不允许执行此家庭或订阅操作。",
}
var registrationCountries = map[string][2]string{
	"PT": {"pt-PT", "Europe/Lisbon"},
	"CM": {"fr-CM", "Africa/Douala"},
	"PL": {"pl-PL", "Europe/Warsaw"}, "CO": {"es-CO", "America/Bogota"},
	"GB": {"en-GB", "Europe/London"}, "US": {"en-US", "America/New_York"},
	"CA": {"en-CA", "America/Toronto"}, "AU": {"en-AU", "Australia/Sydney"},
	"CN": {"zh-CN", "Asia/Shanghai"}, "DE": {"de-DE", "Europe/Berlin"},
	"FR": {"fr-FR", "Europe/Paris"}, "SG": {"en-SG", "Asia/Singapore"},
	"HK": {"zh-HK", "Asia/Hong_Kong"}, "JP": {"ja-JP", "Asia/Tokyo"},
	"ID": {"en-ID", "Asia/Jakarta"}, "VN": {"en-VN", "Asia/Ho_Chi_Minh"},
}

func strongRegistrationPassword(value string) bool {
	if len(value) < 8 || len(value) > 256 {
		return false
	}
	characters := []rune(value)
	for i := 2; i < len(characters); i++ {
		if characters[i] == characters[i-1] && characters[i] == characters[i-2] {
			return false
		}
	}
	for _, pattern := range []string{`[A-Z]`, `[a-z]`, `[0-9]`, `[^A-Za-z0-9]`} {
		if !regexp.MustCompile(pattern).MatchString(value) {
			return false
		}
	}
	return true
}

func validateRegistration(body registerRequest) error {
	if err := validateBrowserSelection(body); err != nil {
		return err
	}
	if err := body.Family.validate(); err != nil {
		return err
	}
	if body.Automatic {
		if body.RetryOf != "" {
			return errors.New("自动任务请在原任务中核实，不能换任务重购")
		}
		if len(body.PhoneCC) != 2 || !strings.Contains("|GB|CA|ID|US|VN|PL|CO|PT|AO|CM|", "|"+body.PhoneCC+"|") {
			return errors.New("不支持的自动购号国家")
		}
		if !body.AcceptTerms || (body.CaptchaProvider != "yes" && body.CaptchaProvider != "manual" && body.CaptchaProvider != "local-first") {
			return errors.New("请确认条款和验证码配置")
		}
		if body.Egress.Mode == "roxy" && (body.Egress.ProxyPort < 1 || body.Egress.ProxyPort > 65535) {
			return errors.New("代理端口无效")
		}
		return nil
	}
	if len(body.Email) > 254 || !registerEmailPattern.MatchString(body.Email) {
		return errors.New("请输入有效邮箱")
	}
	domain := strings.ToLower(strings.SplitN(body.Email, "@", 2)[1])
	if domain == "outlook.com" || domain == "icloud.com" {
		return errors.New("当前建号流程不支持该邮箱域名")
	}
	if !strongRegistrationPassword(body.Password) {
		return errors.New("密码需至少 8 位，包含大小写字母、数字和特殊字符，不能连续重复同一字符 3 次")
	}
	if _, ok := registrationCountries[body.PhoneCC]; !ok {
		return errors.New("不支持的号码国家")
	}
	if !registerPhonePattern.MatchString(body.Phone) || !activationPattern.MatchString(body.Activation) {
		return errors.New("请填写号码和有效的激活 ID")
	}
	if !body.ExpiresAt.After(time.Now()) {
		return errors.New("请填写接码平台显示的号码到期时间")
	}
	if body.Platform != "grizzly" && body.Platform != "hero" {
		return errors.New("不支持的接码平台")
	}
	if body.Egress.Mode == "roxy" && (body.Egress.ProxyPort < 1 || body.Egress.ProxyPort > 65535) {
		return errors.New("代理端口必须在 1–65535 之间")
	}
	if body.CaptchaProvider != "yes" && body.CaptchaProvider != "manual" && body.CaptchaProvider != "local-first" {
		return errors.New("当前面板使用 YesCaptcha")
	}
	if !body.AcceptTerms {
		return errors.New("需要确认同意 Apple 和 iCloud 条款")
	}
	if body.RetryOf != "" && !registerIDPattern.MatchString(body.RetryOf) {
		return errors.New("重试任务无效")
	}
	return nil
}

func readRegisterJSON(file string, value any) error {
	f, err := os.Open(file)
	if err != nil {
		return err
	}
	defer f.Close()
	return json.NewDecoder(io.LimitReader(f, 2<<20)).Decode(value)
}

func writeRegisterJSON(file string, value any) error {
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(file), ".register-*.tmp")
	if err != nil {
		return err
	}
	name := f.Name()
	defer os.Remove(name)
	if err = f.Chmod(0600); err == nil {
		_, err = f.Write(data)
	}
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(name, file)
}

func (s *Server) registerRoot() string            { return filepath.Join(s.config.RepoRoot, ".cache", "panel") }
func (s *Server) registerFolder(id string) string { return filepath.Join(s.registerRoot(), id) }
func (s *Server) pipelineAccount(account *Account) bool {
	return account != nil && registerIDPattern.MatchString(account.ID) && filepath.Clean(account.Dir) == s.registerFolder(account.ID)
}

func (s *Server) registerSettings() (registerSettings, error) {
	var settings registerSettings
	if readRegisterJSON(s.registerConfigFile(), &settings) != nil {
		s.resourceDefaults(&settings)
		return settings, errors.New("服务端尚未配置 registration-config.json")
	}
	s.resourceDefaults(&settings)
	return settings, nil
}

func (s *Server) registerCommand(args ...string) *exec.Cmd {
	all := append([]string{filepath.Join(s.config.RepoRoot, "tools", "apple-pipeline", "pipeline.py")}, args...)
	command := exec.Command(s.config.Python, all...)
	command.Dir = s.config.RepoRoot
	command.Env = append(os.Environ(), "APPLESERVICES_PIPELINE_STATE="+s.registerRoot())
	configureProcess(command)
	return command
}

func retryableReceipt(receipt pipelineReceipt) bool {
	return !receipt.Active && !receipt.AccountCreated && (receipt.CreationRejected || (!receipt.RegistrationStarted && (receipt.Status == "failed" || receipt.Status == "usage" || receipt.Status == "cancelled")))
}

func (s *Server) startRegistration(body registerRequest) (string, error) {
	s.registerMu.Lock()
	defer s.registerMu.Unlock()
	if body.BrowserMode == "" {
		body.BrowserMode = "forge"
	}
	// Existing clients still send the retired local-first policy.
	if body.BrowserMode == "local" && body.CaptchaProvider == "local-first" {
		body.CaptchaProvider = "yes"
	}
	if err := validateRegistration(body); err != nil {
		return "", err
	}
	if body.Family.Role == "organizer" && body.Family.Region != "CN" && !s.config.AllowSubscription {
		return "", errors.New("自动订阅尚未开启；需服务端显式 --allow-subscription，当前不会开始建号或扣费")
	}
	if body.Family.Role == "member" && !s.readyFamilyOrganizer(body.Family.Organizer) {
		return "", errors.New("请选择已完成建组和储存共享的母号")
	}
	if body.Family.Role == "member" {
		var family registrationFamilyReady
		if readRegisterJSON(filepath.Join(s.lookup(body.Family.Organizer).Dir, "family-ready.json"), &family) != nil {
			return "", errors.New("母号地区信息不可读")
		}
		body.Family.Region = family.Region
	}
	if body.Family.Role == "organizer" || body.Family.Role == "member" {
		if info, err := os.Stat(filepath.Join(filepath.Dir(s.config.Worker), "familyinspect.exe")); err != nil || !info.Mode().IsRegular() {
			return "", errors.New("家庭工具未构建，当前不会开始建号或扣费")
		}
	}
	settings, err := s.registerSettings()
	if err != nil {
		return "", err
	}
	if body.BrowserMode == "forge" {
		for _, key := range []string{"token", "workspaceId", "projectId"} {
			if value, ok := settings.Roxy[key].(string); !ok || strings.TrimSpace(value) == "" {
				return "", errors.New("服务端 Forge 配置不完整")
			}
		}
	} else if body.Egress.Mode == "local" && !validLocalBrowserProxy(settings.Resources.LocalBrowserProxy) {
		return "", errors.New("请先保存本机 Chrome 的代理地址，须为带端口的本机 HTTP、HTTPS 或 SOCKS5 地址")
	}
	if body.Automatic {
		if !s.config.AllowPurchase {
			return "", errors.New("真实购号默认关闭；价格商定并配置后需显式 --allow-purchase")
		}
		if !settings.Purchase.valid() {
			return "", errors.New("购号价格和总预算尚未配置")
		}
		if settings.Resources.SMSProvider == "hero" {
			if body.PhoneCC != settings.Resources.PhoneCountry {
				return "", errors.New("号码国家与保存的 Hero 设置不一致，请刷新资源设置")
			}
			if settings.Resources.DurationHours != 0 && (settings.Resources.DurationHours != 24 || !settings.Resources.AcceptRentalPriceChange) {
				return "", errors.New("一天租期需确认供应商不保证下单价格上限")
			}
		}
		if err := s.prepareAutomaticRegistration(&body, settings); err != nil {
			return "", err
		}
	}
	key := smsKey(body.Platform)
	if key == "" && !body.Automatic {
		return "", errors.New("服务端缺少所选接码平台的 API_KEY 环境变量")
	}
	if body.CaptchaProvider == "yes" && os.Getenv("YESCAPTCHA_KEY") == "" {
		return "", errors.New("服务端缺少 YESCAPTCHA_KEY 环境变量")
	}
	if _, err := exec.LookPath(s.config.Python); err != nil {
		return "", errors.New("无法找到 Python")
	}
	if _, err := exec.LookPath("node"); err != nil {
		return "", errors.New("无法找到 Node.js")
	}
	for _, binary := range []string{"login.exe", "appleweb.exe", "trusted-device.exe"} {
		if _, err := os.Stat(filepath.Join(s.config.RepoRoot, "bin", binary)); err != nil {
			return "", errors.New("请先构建产线所需的三个程序")
		}
	}
	s.accountsMu.Lock()
	for _, account := range s.accounts {
		if strings.EqualFold(account.AppleID, body.Email) {
			s.accountsMu.Unlock()
			return "", errors.New("账号已在列表中，无需重新注册")
		}
	}
	s.accountsMu.Unlock()
	// A retry must use a new activation and a proven rejection, never an unknown write.
	identity := registrationIdentity{}
	if body.RetryOf != "" {
		var receipt pipelineReceipt
		var prior struct {
			Email    string `json:"email"`
			First    string `json:"first"`
			Last     string `json:"last"`
			Birthday string `json:"birthday"`
			SMS      struct {
				Activation string `json:"activation"`
			} `json:"sms"`
		}
		folder := s.registerFolder(body.RetryOf)
		if readRegisterJSON(filepath.Join(folder, "result.json"), &receipt) != nil || !retryableReceipt(receipt) || readRegisterJSON(filepath.Join(folder, "input.json"), &prior) != nil || !strings.EqualFold(prior.Email, body.Email) || prior.SMS.Activation == body.Activation {
			return "", errors.New("仅明确失败的同一账号可用新号码重试；未知结果需先核实")
		}
		identity = registrationIdentity{First: prior.First, Last: prior.Last, Birthday: prior.Birthday}
	}
	if !validRegistrationIdentity(identity, time.Now()) {
		identity, err = newRegistrationIdentity(time.Now())
		if err != nil {
			return "", errors.New("无法生成独立身份资料")
		}
	}
	// Also reject duplicate clicks before the child has created its reservation.
	files, _ := filepath.Glob(filepath.Join(s.registerRoot(), "reg-*", "request.json"))
	for _, file := range files {
		var prior struct {
			Email string `json:"email"`
			SMS   struct {
				Activation string `json:"activation"`
				API        string `json:"api"`
			} `json:"sms"`
		}
		if readRegisterJSON(file, &prior) != nil {
			return "", errors.New("历史任务不可读，请先检查本地状态")
		}
		if body.Email != "" && strings.EqualFold(prior.Email, body.Email) && filepath.Base(filepath.Dir(file)) != body.RetryOf {
			var previous pipelineReceipt
			if body.RetryOf == "" || readRegisterJSON(filepath.Join(filepath.Dir(file), "result.json"), &previous) != nil || !retryableReceipt(previous) {
				return "", errors.New("该邮箱已有任务，请查看原任务")
			}
		}
		if !body.Automatic && body.Activation != "" && prior.SMS.Activation == body.Activation && strings.Contains(prior.SMS.API, body.Platform) {
			return "", errors.New("该激活 ID 已用于任务，请使用新的号码")
		}
	}
	random := make([]byte, 8)
	if _, err := rand.Read(random); err != nil {
		return "", errors.New("无法创建任务标识")
	}
	id := "reg-" + time.Now().Format("20060102") + "-" + hex.EncodeToString(random)
	folder := s.registerFolder(id)
	roxy := settings.Roxy
	if roxy == nil {
		roxy = map[string]any{}
	}
	accountCountry := "US"
	if body.Family.Role == "organizer" || body.Family.Role == "member" {
		accountCountry = body.Family.Region
	}
	locale := registrationCountries[accountCountry]
	roxy["locale"], roxy["timeZone"] = locale[0], locale[1]
	if body.Egress.Mode == "roxy" {
		proxy, proxyErr := resourceProxy(settings, accountCountry, body.Egress.ProxyPort)
		if proxyErr != nil {
			return "", proxyErr
		}
		roxy["proxyInfo"] = proxy
	} else {
		delete(roxy, "proxyInfo")
	}
	api := "https://api.grizzlysms.com/stubs/handler_api.php"
	if body.Platform == "hero" {
		api = "https://hero-sms.com/stubs/handler_api.php"
	}
	method, methodErr := registrationMethodFor(folder, body.RegistrationMethod)
	if methodErr != nil {
		return "", methodErr
	}
	if method == methodProtocol {
		if err := ensureProtocolDir(folder); err != nil {
			return "", errors.New("无法创建协议任务目录")
		}
	}
	manifest := map[string]any{"job_id": id, "email": body.Email, "password": body.Password, "accept_terms": true,
		"first": identity.First, "last": identity.Last, "birthday": identity.Birthday,
		"account_country":     "US",
		"registration_method": method,
		"registrationMethod":  method,
		"browser_mode":        body.BrowserMode,
		"page_locale":         body.PageLocale,
		"family":              body.Family,
		"handoff":             "dashboard", "panel_bridge": map[string]string{"url": s.URL() + "/api/register/" + id + "/handoff", "token": s.token},
		"email_code_file": filepath.Join(folder, "email-code.txt"), "captcha_solver": body.CaptchaProvider,
		"egress_mode": body.Egress.Mode, "roxy": roxy,
		"sms": map[string]any{"api": api, "key": key, "activation": body.Activation, "phone": body.Phone, "phonecc": body.PhoneCC, "expires_at": body.ExpiresAt.Format(time.RFC3339)}}
	if body.BrowserMode == "local" && body.Egress.Mode == "local" {
		manifest["local_browser_proxy"] = settings.Resources.LocalBrowserProxy
	}
	if body.BrowserMode == "local" {
		manifest["roxy"] = map[string]any{}
	}
	if body.Automatic {
		delete(manifest, "email_code_file")
		if settings.Resources.MailProvider == "otpgmail" && settings.Resources.OrderFile == "" {
			if err := privatefs.EnsureDir(folder); err != nil {
				return "", errors.New("无法创建私有任务目录")
			}
			manifest["mail_purchase"] = map[string]any{"credentialFile": settings.Resources.CredentialFile,
				"warehouse": settings.Resources.MailWarehouse, "max_price_vnd": settings.Resources.MailMaxPriceVND}
			manifest["otpgmail_order_file"] = filepath.Join(folder, "otpgmail-order.json")
		} else if settings.Resources.MailProvider == "otpgmail" {
			order := body.mailOrder
			if order == nil || !strings.EqualFold(order.Email, body.Email) {
				return "", errors.New("邮箱订单发生变化，请核实后继续")
			}
			if err := privatefs.EnsureDir(folder); err != nil {
				return "", errors.New("无法创建私有任务目录")
			}
			orderPath := filepath.Join(folder, "otpgmail-order.json")
			if err := writeRegisterJSON(orderPath, order); err != nil {
				return "", errors.New("无法冻结邮箱订单")
			}
			manifest["otpgmail_order_file"] = orderPath
		} else {
			manifest["code_pool_config"] = settings.CodePoolConfig
		}
		manifest["sms"] = map[string]any{"auto_purchase": true, "phonecc": body.PhoneCC, "currency": settings.Purchase.Currency, "max_price": settings.Purchase.MaxPrice, "max_total": settings.Purchase.MaxTotal,
			"providers": []string{settings.Resources.SMSProvider}, "duration_hours": settings.Resources.DurationHours, "accept_rental_price_change": settings.Resources.AcceptRentalPriceChange}
	}
	if body.Family.Role == "organizer" || body.Family.Role == "member" {
		manifest["account_country"] = body.Family.Region
	}
	if method == methodProtocol {
		// The pipeline owns purchasing, refunds and cleanup; it hands these paths
		// to the protocol adapter so the adapter never guesses a directory.
		protocol := map[string]any{}
		for key, value := range protocolPaths(folder) {
			protocol[key] = value
		}
		protocol["auto_codes"] = body.Automatic
		manifest["protocol"] = protocol
	}
	if body.RetryOf != "" {
		manifest["retry_of"] = body.RetryOf
	}
	if err := os.MkdirAll(folder, 0700); err != nil {
		return "", errors.New("无法创建任务目录")
	}
	if err := writeRegisterJSON(filepath.Join(folder, "request.json"), manifest); err != nil {
		return "", errors.New("无法保存私有任务参数")
	}
	meta := registerMeta{StartedAt: time.Now().UTC()}
	if err := writeRegisterJSON(filepath.Join(folder, "panel.json"), meta); err != nil {
		return "", errors.New("无法保存任务进度")
	}
	program, programArgs := s.registrationProgram(folder, method)
	if body.Automatic && s.config.AllowPurchase {
		programArgs = append(programArgs, "--allow-purchase")
	}
	command := exec.Command(program, programArgs...)
	command.Dir = s.config.RepoRoot
	command.Env = append(os.Environ(), "APPLESERVICES_PIPELINE_STATE="+s.registerRoot())
	// Existing launchers may supply either alias. The pipeline reads these names.
	if value := smsKey("hero"); value != "" {
		command.Env = append(command.Env, "SMS_API_KEY_HERO="+value)
	}
	if value := smsKey("grizzly"); value != "" {
		command.Env = append(command.Env, "SMS_API_KEY="+value)
	}
	configureProcess(command)
	if err := command.Start(); err != nil {
		code := -1
		now := time.Now().UTC()
		meta.ExitCode, meta.FinishedAt = &code, &now
		_ = writeRegisterJSON(filepath.Join(folder, "panel.json"), meta)
		return "", errors.New("产线启动失败，请检查 Python 配置")
	}
	s.trackRunner(func() {
		_ = command.Wait()
		code := command.ProcessState.ExitCode()
		now := time.Now().UTC()
		s.registerMu.Lock()
		_ = readRegisterJSON(filepath.Join(folder, "panel.json"), &meta)
		meta.ExitCode, meta.FinishedAt = &code, &now
		_ = writeRegisterJSON(filepath.Join(folder, "panel.json"), meta)
		s.registerMu.Unlock()
	})
	return id, nil
}

func (s *Server) registerView(id string) map[string]any {
	var meta registerMeta
	var receipt pipelineReceipt
	folder := s.registerFolder(id)
	var request struct {
		BrowserMode string             `json:"browser_mode"`
		Family      registrationFamily `json:"family"`
		SMS         struct {
			Auto bool `json:"auto_purchase"`
		} `json:"sms"`
	}
	_ = readRegisterJSON(filepath.Join(folder, "request.json"), &request)
	if request.BrowserMode == "" {
		request.BrowserMode = "forge"
	}
	_ = readRegisterJSON(filepath.Join(folder, "panel.json"), &meta)
	err := readRegisterJSON(filepath.Join(folder, "result.json"), &receipt)
	if err != nil {
		receipt.Stage, receipt.Status = "create", "queued"
		if meta.ExitCode != nil || time.Since(meta.StartedAt) > 30*time.Second {
			receipt.Status = "needs_review"
		}
	}
	active := receipt.Active && (receipt.HeartbeatAt.IsZero() || time.Since(receipt.HeartbeatAt) < 45*time.Second || time.Now().Before(receipt.HeartbeatDeadline))
	state, stage := receipt.Status, receipt.Stage
	if stage == "create" {
		stage = "creating"
	}
	if stage == "gsa" {
		stage = "twofa"
	}
	if state == "ready" {
		stage = "done"
	}
	if state == "queued" && err != nil {
		stage = "queued"
	}
	if receipt.Active && !active {
		state = "needs_review"
	}
	end := time.Now()
	if meta.FinishedAt != nil {
		end = *meta.FinishedAt
	}
	return map[string]any{"jobId": id, "state": state, "stage": stage, "startedAt": meta.StartedAt, "elapsedMs": end.Sub(meta.StartedAt).Milliseconds(),
		"automatic": request.SMS.Auto, "browserMode": request.BrowserMode, "handoffComplete": receipt.HandoffComplete, "familyRole": request.Family.Role, "familyComplete": receipt.FamilyComplete,
		"message":  registerMessages[receipt.Reason],
		"exitCode": meta.ExitCode, "active": active, "canRetry": !request.SMS.Auto && retryableReceipt(receipt), "imported": meta.Imported || receipt.HandoffComplete, "spend": receipt.Spend,
		"refundPending": receipt.RefundPending, "refundDeferred": receipt.RefundDeferred, "refundConfirmed": receipt.RefundConfirmed,
		"cleanupPending": receipt.CleanupPending, "cooldownUntil": receipt.CooldownUntil}
}

func (s *Server) serveRegistration(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/api/register/resources" || r.URL.Path == "/api/register/resources/check" {
		s.serveResources(w, r)
		return
	}
	if r.URL.Path == "/api/register/config" {
		if r.Method != "GET" {
			w.WriteHeader(405)
			return
		}
		s.registerMu.Lock()
		settings, err := s.registerSettings()
		s.registerMu.Unlock()
		_, orderErr := loadOTPGmailOrder(settings.Resources)
		if settings.Resources.OrderFile == "" {
			orderErr = validateMailPurchase(settings.Resources)
		}
		json.NewEncoder(w).Encode(map[string]any{"purchaseEnabled": s.config.AllowPurchase, "subscriptionEnabled": s.config.AllowSubscription, "familyOrganizers": s.familyOrganizers(), "budgetConfigured": err == nil && settings.Purchase.valid(), "mailboxConfigured": err == nil && ((settings.Resources.MailProvider == "otpgmail" && orderErr == nil) || (settings.Resources.MailProvider == "outlook" && settings.CodePoolConfig != "")), "smsConfigured": smsKey(settings.Resources.SMSProvider) != "", "resources": settings.Resources})
		return
	}
	if r.URL.Path == "/api/register" {
		switch r.Method {
		case "POST":
			var body registerRequest
			if !readJSON(w, r, &body) {
				return
			}
			// Local Chrome creation belongs to the durable serial workbench queue.
			// Keep the Forge implementation and existing handoff/status routes intact.
			if body.BrowserMode == "local" {
				w.WriteHeader(http.StatusConflict)
				json.NewEncoder(w).Encode(map[string]string{"reason": "workbench_creation_required", "message": "本机 Chrome 请通过 /api/workbench/batches 发起，使用已保存配置和串行队列"})
				return
			}
			body.Email = strings.TrimSpace(body.Email)
			id, err := s.startRegistration(body)
			if err != nil {
				w.WriteHeader(400)
				json.NewEncoder(w).Encode(map[string]string{"message": err.Error()})
				return
			}
			w.WriteHeader(202)
			json.NewEncoder(w).Encode(map[string]string{"jobId": id})
		case "GET":
			files, _ := filepath.Glob(filepath.Join(s.registerRoot(), "reg-*", "panel.json"))
			sort.Sort(sort.Reverse(sort.StringSlice(files)))
			jobs := make([]map[string]any, 0)
			for _, file := range files {
				id := filepath.Base(filepath.Dir(file))
				if registerIDPattern.MatchString(id) {
					jobs = append(jobs, s.registerView(id))
				}
			}
			json.NewEncoder(w).Encode(map[string]any{"jobs": jobs})
		default:
			w.WriteHeader(405)
		}
		return
	}
	parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/register/"), "/")
	if len(parts) < 1 || !registerIDPattern.MatchString(parts[0]) {
		http.NotFound(w, r)
		return
	}
	id := parts[0]
	if len(parts) == 2 && parts[1] == "handoff" && r.Method == "POST" {
		s.serveRegistrationHandoff(w, r, id)
		return
	}
	folder := s.registerFolder(id)
	if _, err := os.Stat(filepath.Join(folder, "panel.json")); err != nil {
		http.NotFound(w, r)
		return
	}
	if len(parts) == 1 && r.Method == "GET" {
		json.NewEncoder(w).Encode(s.registerView(id))
		return
	}
	if len(parts) != 2 {
		http.NotFound(w, r)
		return
	}
	switch {
	case parts[1] == "continue-mailbox" && r.Method == "POST":
		s.resumeMailbox(w, r, id)
	case parts[1] == "continue-payment" && r.Method == "POST":
		s.resumeCNPayment(w, r, id)
	case parts[1] == "cancel" && r.Method == "POST":
		var receipt pipelineReceipt
		_ = readRegisterJSON(filepath.Join(folder, "result.json"), &receipt)
		if receipt.Status == "ready" {
			w.WriteHeader(409)
			json.NewEncoder(w).Encode(map[string]string{"message": "任务已完成，不退回已使用的号码"})
			return
		}
		if os.WriteFile(filepath.Join(folder, "cancel.request"), []byte("cancel"), 0600) != nil {
			http.Error(w, `{"message":"取消请求未保存"}`, 500)
			return
		}
		w.WriteHeader(202)
		json.NewEncoder(w).Encode(map[string]string{"message": "已请求取消；未知结果先保留号码，到期后核实并结算"})
	case parts[1] == "input" && r.Method == "POST":
		method, err := frozenRegistrationMethod(folder)
		if err != nil || method != methodBrowser {
			http.Error(w, `{"message":"此接口只接受已确认浏览器任务的邮箱验证码"}`, http.StatusConflict)
			return
		}
		var body struct {
			Code string `json:"code"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		if !regexp.MustCompile(`^[0-9]{4,8}$`).MatchString(body.Code) {
			http.Error(w, `{"message":"请输入 4–8 位邮箱验证码"}`, 400)
			return
		}
		var receipt pipelineReceipt
		_ = readRegisterJSON(filepath.Join(folder, "result.json"), &receipt)
		if !receipt.Active || receipt.Stage != "create" || receipt.Status != "waiting_input" {
			http.Error(w, `{"message":"当前任务没有等待注册验证码"}`, 409)
			return
		}
		if os.WriteFile(filepath.Join(folder, "email-code.txt"), []byte(body.Code), 0600) != nil {
			http.Error(w, `{"message":"验证码保存失败"}`, 500)
			return
		}
		json.NewEncoder(w).Encode(map[string]bool{"ok": true})
	case parts[1] == "log" && r.Method == "GET":
		tail, _ := strconv.Atoi(r.URL.Query().Get("tail"))
		if tail < 1 || tail > 200 {
			tail = 200
		}
		rows := make([]map[string]string, 0)
		if f, err := os.Open(filepath.Join(folder, "events.jsonl")); err == nil {
			defer f.Close()
			scanner := bufio.NewScanner(io.LimitReader(f, 8<<20))
			for scanner.Scan() {
				var row struct {
					Stage     string    `json:"stage"`
					Status    string    `json:"status"`
					UpdatedAt time.Time `json:"updated_at"`
				}
				if json.Unmarshal(scanner.Bytes(), &row) != nil {
					continue
				}
				// Only known enums cross the UI boundary, never reason/output strings.
				if !strings.Contains("|mailbox|create|login|terms|gsa|device|keepalive|subscription|family|", "|"+row.Stage+"|") || !strings.Contains("|queued|running|waiting_input|ready|failed|usage|unknown|needs_review|rate_limited|needs_login|cancelled|", "|"+row.Status+"|") {
					continue
				}
				rows = append(rows, map[string]string{"stage": row.Stage, "state": row.Status, "at": row.UpdatedAt.Format(time.RFC3339)})
				if len(rows) > tail {
					rows = rows[1:]
				}
			}
		}
		json.NewEncoder(w).Encode(rows)
	case parts[1] == "evidence" && r.Method == "GET":
		name := r.URL.Query().Get("name")
		if name == "" {
			names := make([]string, 0)
			files, _ := os.ReadDir(folder)
			for _, file := range files {
				if !file.IsDir() && safeEvidenceName(file.Name()) {
					names = append(names, file.Name())
				}
			}
			json.NewEncoder(w).Encode(names)
			return
		}
		if !safeEvidenceName(name) {
			http.NotFound(w, r)
			return
		}
		info, err := os.Lstat(filepath.Join(folder, name))
		if err != nil || !info.Mode().IsRegular() || info.Size() > 20<<20 {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "image/png")
		http.ServeFile(w, r, filepath.Join(folder, name))
	default:
		w.WriteHeader(405)
	}
}

func safeEvidenceName(name string) bool {
	return regexp.MustCompile(`^[A-Za-z0-9_-]+\.png$`).MatchString(name)
}

func (s *Server) importRegistration(id string) {
	s.registerMu.Lock()
	defer s.registerMu.Unlock()
	folder := s.registerFolder(id)
	var meta registerMeta
	var receipt pipelineReceipt
	if readRegisterJSON(filepath.Join(folder, "panel.json"), &meta) != nil || meta.Imported || readRegisterJSON(filepath.Join(folder, "result.json"), &receipt) != nil || receipt.Status != "ready" || !receipt.RegistrationAccepted {
		return
	}
	var input struct {
		Email string `json:"email"`
	}
	if readRegisterJSON(filepath.Join(folder, "input.json"), &input) != nil || !acceptedCheckpointReady(folder, input.Email) || !verifiedGSACheckpointReady(folder, input.Email) {
		return
	}
	s.accountsMu.Lock()
	defer s.accountsMu.Unlock()
	if s.registryNote != "" {
		return
	}
	for _, account := range s.accounts {
		if strings.EqualFold(account.AppleID, input.Email) {
			if account.ID == id {
				meta.Imported = true
				_ = writeRegisterJSON(filepath.Join(folder, "panel.json"), meta)
			}
			return
		}
	}
	entries := make([]*registryEntry, 0, len(s.accounts)+1)
	for _, a := range s.accounts {
		entries = append(entries, &registryEntry{ID: a.ID, Name: a.Name, AppleID: a.AppleID, Dir: a.Dir, CreatedAt: a.CreatedAt})
	}
	name := "Apple " + id[len(id)-6:]
	entries = append(entries, &registryEntry{ID: id, Name: name, AppleID: input.Email, Dir: folder, CreatedAt: meta.StartedAt.Format(time.RFC3339)})
	if s.saveAccountRegistry(entries) != nil {
		return
	}
	s.accounts = append(s.accounts, &Account{ID: id, Name: name, AppleID: input.Email, Dir: folder, CreatedAt: meta.StartedAt.Format(time.RFC3339), message: "产线已完成；网页会话每 10 分钟验证，设备受信任状态尚未证实"})
	meta.Imported = true
	_ = writeRegisterJSON(filepath.Join(folder, "panel.json"), meta)
}

func (s *Server) maintainRegistrations(ctx context.Context) {
	if s.config.RepoRoot == "" {
		return
	}
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		if ctx.Err() != nil {
			return
		}
		files, _ := filepath.Glob(filepath.Join(s.registerRoot(), "reg-*", "panel.json"))
		if len(files) > 0 {
			// Per-job Python locks exclude active children and other panel instances.
			command := s.registerCommand("maintain-once")
			_ = command.Run()
			for _, file := range files {
				id := filepath.Base(filepath.Dir(file))
				if registerIDPattern.MatchString(id) {
					s.importRegistration(id)
				}
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
