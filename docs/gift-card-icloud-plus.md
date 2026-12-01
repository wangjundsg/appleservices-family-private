# 礼品卡兑换后开通 50GB

后端命令行适配器复用 `tools/icloudpurchase` 的原生 Store 会话与 50GB 购买入口，处理美国商店的账户余额礼品码，不自动改区。2026-11-30 已由工作台家庭任务串联；真实兑换与开通仍需分别验收。

## 已实现与待联调

- 从 Apple 实时 Store bag 取得账户查询地址。CLI 使用认证会话对应 pod 的旧版 `/WebObjects/MZFinance.woa/wa/redeemCodeSrv` 表单兑换，限制域名、路径及重定向；现代 `/commerce/codeDetails` 不再是旧版兑换的必经预检。
- 核对 Store/iCloud 账号绑定、美国 storefront、账户查询返回的账号及地区；不会把公共 bag 的默认地区当成账号地区。
- 读取现有账单资料与美元余额。已有姓名和地址由 Apple 原样保留，不发送资料修改请求。缺少 `fullName`、`street1`、`cityStateZip` 时仅输出观察到的缺项；字段为空不等于 Apple 要求补填，实际账单拒绝或补填对话仍须停止处理。余额未知不等于零：可以兑换已明确授权、绑定本母号的一张卡；购买仍必须等待明确余额。已确认足额余额优先使用，已兑换卡不能因余额暂时未知而再次消费。
- 先检查会话、账号和美国地区，再单次兑换。旧版准备阶段不发送卡码，也不声称已验证卡码有效；实际卡码只在持久意图保存后提交。将账户与卡码的摘要作为持久提交标记，换一个运行日志也不能自动再次兑换同一张卡。
- 兑换成功必须同时满足：明确成功回执、回执账号匹配、明确美元入账数、重新查询的余额与回执一致；兑换前余额已知时，还要求余额增量等于本次入账额。空响应、错误、要求重放、验证弹窗和余额变化不一致都停止后续购买。
- 已到账且余额至少覆盖基础月价后，重新核对实时 50GB 报价，调用原有购买流程。完成判定同时要求成功回执、匹配的订阅和真实付费容量。

**2026-12-02 旧版真实兑换、美区 50GB 开通和关闭续费已分别通过。** 原母号单次兑换收到 `status=0`、匹配账号、美元入账及总额，随后独立账户查询确认余额。补齐用户提供的账单资料后，实际付费容量与订阅通过核验，关闭续费后容量保留。母号家庭共享已开启，五位成员加入仍未完成。卡码、账号和回执仅保留在私有目录；合成测试不代替真实验收。未知响应结构保持停止状态，不猜测金额、货币、地区或成功状态。

缺少资料时的模板写入、自动改区、兑换阶段的额外条款/身份证/礼品卡附加验证均未实现。后续拿到测试账号与真实必填字段后，再接入缺项补全；不要拿模板覆盖已有资料。已有登录/设备激活自动条款处理及购买条款处理不受影响。

## 运行

先通过既有激活流程取得有效 iCloud checkpoint；通过同账号 Store 认证取得私有 Store checkpoint。所有输入和日志都放在当前用户独占、Git 忽略的目录中。示例仅使用占位路径；卡码不放到参数、环境变量、普通日志或仓库。

```powershell
go build -o bin/icloudpurchase.exe ./tools/icloudpurchase

# APPLESERVICES_APPLEID 通过当前进程环境提供；Store checkpoint 必须属于同账号及本机 GUID。
# 只查询账号与地区准备情况，不发送卡码、不兑换、不下单。
.\bin\icloudpurchase.exe -claude-skill -native-store `
  -dir <private-account-dir> -accepted <private-icloud-checkpoint> `
  -store-session-in <private-store-checkpoint> -journal <new-private-preflight.jsonl> `
  -gift-card-file <private-card.txt> -gift-card-country US -gift-card-check-only

# 仅在卡码兑换及 USD 0.99/月（另加适用税费、自动续费）均已得到授权后运行。
.\bin\icloudpurchase.exe -claude-skill -native-store -confirm-us-50gb `
  -dir <private-account-dir> -accepted <private-icloud-checkpoint> `
  -store-session-in <private-store-checkpoint> -journal <new-private-attempt.jsonl> `
  -gift-card-file <private-card.txt> -gift-card-country US -confirm-gift-card
```

准备查询仍需有效 iCloud/Store 会话；不会建立网页 iCloud 登录来兑换。新建 Store 会话也可以复用原入口的验证码选项。新输入卡码目前限定为以 X 开头的 16 位字母数字兑换码。

余额检查只覆盖基础月价，**不计算账单地址的税额，也不保证只从礼品卡余额扣款**。Apple 可能要求补足余额或使用现有付款方式。不要把 `$1` 当成含税购买保证；真实下单前说明金额、税费和续费。现有有效订阅会阻止该组合流程兑换及再次购买。

如果兑换完成但购买失败：保留兑换提交标记与私有日志，重新查询余额、订阅和容量后，使用原有“不带 gift-card 参数”的购买入口续办，不能重新兑换。结果不明确时，提交标记必须保留；不要删除标记来试错。卡码文件由用户管理，程序不会自动删除原文件。

显式设置 `APPLESERVICES_STORE_AUTH_DIAGNOSTIC_DIR` 时，兑换响应单独保存到受保护的私有目录；发送前先确保能创建证据文件。普通日志、工作台响应与 Git 不包含原始回执。未启用诊断时仍保留脱敏的兑换结果与持久防重复标记。

## 依据和验证边界

2026-11-24 实际读取公开 bag，三个地址均存在：`accountSummaryGraphQL` → `/account/v1/summary/graphql`；`codeDetails` → `/commerce/codeDetails`；`redeemCodeSrv` → `/commerce/redeemCodeSrv`。

请求及回执字段参考 [Apple 公开账户前端](https://apps.mzstatic.com/content/1ae2998afc5d4d6cabf5effc124a94f6/account/settings) 中的 account summary 查询、兑换服务与回执转换代码。公开前端不是 Apple 承诺稳定的第三方 API；原生容器可能附加本适配器尚未验证的认证行为。真实账号返回形状不同须先定位，不放宽成功判定来“通过”。

[Apple 说明礼品卡的地区限制](https://support.apple.com/en-md/108285)，并说明 [Apple 账户余额可以用于 iCloud+](https://support.apple.com/en-gb/118245)。以上规则不代表本实现已获真实购买成功。

模拟测试覆盖正常入账、账户/地区不匹配、缺失账单字段、恶意接口地址、空响应、HTML、重定向、超时后查询、要求重放、入账数不一致、持久防重复标记和付费容量缺失。

## 2026-11-30 实际联调

原作者提交 `8c3c7ac` 已提供美区 50GB / USD 99 分的原生购买与订阅核验，本适配器继续复用该流程。该提交的购买入口不接收礼品卡码；卡密入账与余额购买属于不同阶段，不能把兑换预检失败解释为原美区购买不受支持。

目前已核实验收账号为美国区，官方账户页面显示 US$0.00。原生账户查询的余额字段却为 null，保持未确认。新建同账号商店会话后，兑换预检仍返回 HTTP 401 / authentication；不能解释为卡码无效、地区不符或账单地址拒绝。没有获得入账回执，不执行后续购买。

Music 网页的促销代码界面报错；只读复现拦截了后续写入，未观察到实际兑换提交。保留原任务、卡绑定及未知操作记录，不能仅凭页面错误自动清除防重复标记。所有账号、卡码、响应和用户地址留在私有目录。
