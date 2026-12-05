# 中转站账号/实例发现类项目调研

> 调研目标：第三方面板（New-API / One-API / OneHub / DoneHub / Veloera / AnyRouter / Sub2API 等）账号聚合工具**如何程序化发现面板、登录、读取账号/密钥/余额/用量/模型**，为同机运行的检测器提供可复用的指纹、端点集与发现清单。
> 调研方式：只读分析源码（`git clone --depth 1` 到 `D:/AI工作/ai-checker/.research/`），不执行任何被测代码。
> 调研日期：2026-12-04。

---

## 1 调研范围与结论摘要

| 项目 | 星标 | 许可 | 语言/形态 | 支持的 Panel | 核心能力 |
|---|---|---|---|---|---|
| [qixing-jk/all-api-hub](https://github.com/qixing-jk/all-api-hub) `bc44df0a29e806cf0e04d6b5234f1ece9d07a1f7` | 5101 | AGPL-3.0 | TypeScript（WXT 浏览器扩展） | 50+ 站点类型：one-api / new-api / Veloera / one-hub / done-hub / anyrouter / sub2api / VoAPI / Rix-API / neo-Api / Shell-API / ModelFlare / wong-gongyi + 商业远站（openrouter、novita、vercel-ai-gateway、aimlapi…） | 余额/用量看板、自动签到、一键开 Key、价格对比、健康检查、渠道管理（管理员密钥）、WebDAV 备份 |
| [cita-777/metapi](https://github.com/cita-777/metapi) `e1cd08c2d72ca27620467775bf887adf5ade682c` | 3336 | MIT | TypeScript（Fastify 服务 + Web + Electron） | new-api / one-api / Veloera / one-hub / done-hub / anyrouter / sub2api / orcarouter / cheaperinference / openai / claude / gemini / codex / antigravity / cliproxyapi | 站点聚合 + 统一入口（反代）、余额/用量/签到/倍率/模型同步、签到预设探测、站点级代理 |
| [NerverDevs/nervecenter](https://github.com/NerverDevs/nervecenter) `a5f69aa9a0b1d77b87ba374a0e86fc1397d48771` | 817 | MIT | Go（`main` 分支=CLIProxyAPI fork + 落地页） | 落地页宣称 new-api / sub2api | **仓库内无面板管理实现**：main 分支即 CLIProxyAPI v8（`go.mod: module github.com/router-for-me/CLIProxyAPI/v8`）+ 营销页；账号管理中心为闭源 SaaS（nvcenter.cc） |
| [Al-assad/newapi-lens](https://github.com/Al-assad/newapi-lens) `85306c4e974de4e904907d38c0f6bd1fbdbff8d6` | 0 | AGPL-3.0 | Swift（macOS 菜单栏/仪表盘） | 仅 new-api | 余额、用量趋势、模型分析、日志导出 CSV、429 限速自适应 |
| [WFCrush/astrbot_plugin_relay_checkin](https://github.com/WFCrush/astrbot_plugin_relay_checkin) `58b975d00aef1039a8bd9e216b6ddb9f4c960cbe` | 3 | MIT | Python（AstrBot 插件） | new-api / Veloera 系 | 多站每日签到、三种凭据模式（token/密码/Cookie）、Cloudflare 检测、路径探测 |
| [Wei-Shaw/sub2api](https://github.com/Wei-Shaw/sub2api) `874e1b337a0d3b2c9c476454909cec1df119e8a7` | 46972 | LGPL-3.0 | Go（面板本体） | Sub2API 自身 | **作为暴露面参照分析**：Claude/Gemini/Grok/OpenAI 订阅账号池、用户与管理员 API 全集、step-up 门控 |

**关键结论**：

1. **所有工具都是纯远程 API 客户端**（或反代），**没有一个项目读取面板本机 DB 文件/配置**。同机 DB/文件发现（`one-api.db`、`data/hub.db`、Postgres 实例、扩展 LevelDB）是当前生态的空白，是本项目检测器的差异化切入点。
2. 面板识别已形成事实标准的三段式：**域名/URL 规则 → 首页 `<title>` 正则 → `/api/status`+受保护端点指纹**。`one-api` vs `new-api` 的核心区分是 `/api/status` 的 `data.system_name` 是否存在（new-api 有、one-api 无）。
3. **Sub2API 与 New-API 系完全不同的 API 面**：`/api/v1/auth/login`（email+password → access_token+refresh_token）、`/api/v1/auth/me`、`/api/v1/keys`、`/api/v1/subscriptions/*`；检测指纹为未带凭证请求 `/api/v1/auth/me` 返回 `401 {code:"UNAUTHORIZED", message:"Authorization header is required"}`。
4. **Sub2API 管理员 API（`x-api-key`）是本项目最重要的暴露面**：`/api/v1/admin/accounts` 列出订阅账号池（平台、状态、并发、优先级），`/api/v1/admin/accounts/data` 明文导出上游凭证（OAuth/refresh token），后者有 step-up 2FA 门控；部分部署还启用浏览器 PoP（`X-Panel-Proof` ES256）防自动化。
5. 价格数据统一来自公开的 `/api/pricing`（new-api 系）与 `/api/v1/model-plaza`、`/api/v1/channels/available`（sub2api），字段为 `model_ratio / completion_ratio / cache_ratio / model_price / group_ratio` —— 可直接复用于模型比价与"标价 vs 实测"审计。
6. **缺口（本项目可补齐）**：无计费审计（面板标价与实际输出 token/上游账单不核对）、无模型真伪验证（不校验上游模型身份）、无注入/夹带检测、无同机 DB 直读、无渠道 Key 泄露面扫描。

---

## 2 每个项目逐项分析

### 2.1 all-api-hub（qixing-jk/all-api-hub，v4.13.0）

**用途与架构**：浏览器扩展（WXT + React + TS），核心目标"一个扩展管理所有中转站账号"。数仓分层：
- `src/services/accountSiteDefinitions/`：站点类型注册表（identifiers / definitions / deployments / loginProtocols）。
- `src/services/siteDetection/`：站点类型识别（`detectSiteType.ts`）。
- `src/services/apiService/`：按站点族实现 API（`newApiFamily/`、`sub2api/`、`veloera/`、`oneHub/`、`doneHub/`、`shellApiFamily/`、`voapiV2/`、`pmapi/`、`pmplan/` … 共 40+ 目录）。
- `src/services/checkin/`：自动签到（provider 注册表 + 路径探测 + Turnstile 回放）。
- `src/services/managedSites/`：管理员密钥渠道管理。
- 存储：扩展 `browser.storage`（`site_accounts` 键，`src/services/core/storageKeys.ts:187`）+ WebDAV 备份 + JSON 导入导出。

**站点类型全集**（`src/services/accountSiteDefinitions/identifiers.ts:11-70`，50 项）：one-api, new-api, apiyi, laozhang, shell-api, ModelFlare, anyrouter, Veloera, one-hub, done-hub, v-api, voapi-v2, VoAPI, Super-API, Rix-Api, neo-Api, wong-gongyi, sub2api, octopus, axonhub, claude-code-hub, cli-proxy-api, AIHubMix, sharedchat, freemodel, dahl, foxcode, xiaoen, emrank, krill, cubence, RightCode, relayfor, requesty, openrouter, omniroute, gpt-load, magpie, kimi, kimi-global, daya, pmapi, pmplan, aimlapi, grsai, vercel-ai-gateway, novita, nanogpt, teamorouter, refable, midcode, routerpark, unknown。

**Panel 识别指纹**（`src/services/siteDetection/detectSiteType.ts`，入口 `getAccountSiteType()` at :435），按序执行：

1. `isAnyRouterConsole(url)` → 直接判 NEW_API（deployments.ts）。
2. **域名规则**：`getAccountSiteDomainRules()`（definitions 内 `detection.hostnames`）命中即返回，如 AI-ROUTER 的 sub2api 分体域名（`definitions.ts:1109`）。
3. **VoAPI v2 探测**：`GET /api/user/info`（无凭证）；命中条件= HTTP 200 且 `body.code===0` 且 `data` 含 `basicBalance` 或 `bindBalance`（:34, :253-270）。
4. **Sub2API 探测**：`GET /api/v1/auth/me`（credentials:omit）；命中条件= HTTP 401 + Content-Type JSON + body 恰为 `{code:"UNAUTHORIZED", message:"Authorization header is required"}` 两键（:212-231）。注释明确指出该 envelope 来自 `Wei-Shaw/sub2api` 的 `jwt_auth.go`，不可泛化到其它 401。
5. **PM-Plan 探测**：`detectsPmplan(url)`（`/api/me`、`/api/tokens` 契约，`apiService/pmplan/detection`）。
6. **公开状态信号**：`GET /api/status`（`readPublicSiteStatus`，`apiService/newApiFamily/default/accountBootstrap.ts:80-100`）：
   - `data.system_name`（供标题规则复用）；
   - RixAPI 专属字段 `rix_version_message` / `rixapi_license_type` / `rix_license_enabled` 任一存在 → `Rix-Api`（:301）；
   - `ShellApiLogOptimizerEnabled: boolean` 存在 → `Shell-API`；辅助字段 `CustomThemeConfig / CustomDarkThemeConfig / CustomAppList`（:309）。
7. **HTML `<title>` 正则**（`fetchSiteOriginalTitle` :42，用临时窗口上下文绕过 WAF 后取**原始** title）：规则由 `makeTitleRegex`（`definitions.ts:189`）生成：`\b${name}\b`（`-` 变 `[-_ ]?`）：`\bnew[-_ ]?api\b`、`\bone[-_ ]?api\b`、`\bsub2api\b`、`\bVeloera\b`、`\bdone[-_ ]?hub\b`、`\bone[-_ ]?hub\b`、`\blaozhang\s*api\b`、`\bmodel\s*flare\b`、`\bany\s*router\b` 等（:819, :873, :936, :1002, :1043, :1105, :1158, :2097, :2128, :2408, :2439, :2462, :2493, :2514, :2569, :2582）。
8. **兜底：`/api/user/self` Cookie 请求的报错文案匹配**：`detectNewApiFamilySiteTypeFromCompatAuthError`（:186-212）——不同 fork 在缺 `用户ID头` 时报错文案不同，据此反推 panel 类型；兼容头名注册表含 `New-API-User / Veloera-User / X-Api-User / Rix-Api-User / neo-api-user / voapi-user / X-ModelFlare-User`（identifiers.ts 常量 + definitions.ts:206/1032/2077/2430/2505/2551）。

**登录与鉴权**（`apiService/newApiFamily/passwordLogin.ts` + `passwordEncryption.ts`）：
- 前置：`GET /api/status` 读取 `password_login_enabled`（false → 不支持）、`turnstile_check`（true → 需人工交互）、`password_login_encryption_enabled`。
- `POST /api/user/login`，body `{username, password}`；开启加密时 body 为 `{password_encrypted, encryption_key_id}`：
  - `GET /api/user/login/encryption-key` → `{kid, public_key}`（SPKI PEM）；
  - RSA-OAEP-SHA256 直加密；超长密码走 "v2" envelope：RSA 包裹 AES-256-GCM key（label `password-v2`），密文格式 `v2.<b64(wrapped)>.<b64(nonce)>.<b64(ct)>`，AAD `password-v2:<kid>`（`passwordEncryption.ts:32-100`）。
- 响应：`data.require_2fa===true` → 需人工；`data.id` 即 `New-Api-User` 值；部分部署返回 `data.access_token`（dashboard auth bundle，`parseNewApiDashboardAuthBundleResponse`）。
- 自校验：`GET /api/user/self`，头 `Authorization: Bearer <token>` 或 `New-Api-User: <id>`。
- 登出：`POST /api/user/auth/logout`（头 `X-Auth-Session: <sid>`）或 `POST /api/user/logout`（Cookie 会话）。
- 登录方式注册（`definitions.ts:202-214` NEW_API_COMPATIBLE_LOGIN）：`methods: ["github","linuxdo"]`，`userIdHeader: "New-Api-User"`，完成回调路径 `/console, /console/token, /dashboard, /app/tokens`。
- Token 形态：站点系统访问令牌（非 `sk-`）；部分站点 `optionalSkPrefix`（tokenKey 配置）。

**拉取的数据与端点（new-api 系，`apiService/newApiFamily/`）**：

| 端点 | 方法 | 用途 | 关键参数 |
|---|---|---|---|
| `/api/status` | GET | 站点公开状态（system_name、checkin_enabled、price/quota_per_unit、version） | 无 |
| `/api/user/self` | GET | 用户信息+余额（`quota`、`used_quota`、`group`、`github_id`、`linux_do_id`） | 头 New-Api-User / Bearer |
| `/api/user/token` | GET | 获取访问令牌（accountBootstrap.ts:236-248） | — |
| `/api/log/self` | GET | 用量日志 | `type`、`start_timestamp`、`end_timestamp`、`p`（1 起）、`page_size`、`group=""`（accountData.ts:144, :340-360） |
| `/api/log/self/stat` | GET | 今日消费汇总（`data.quota`） | 同上时间参数（accountData.ts:636-652） |
| `/api/token/` | GET | 令牌列表（分页） | `p`、`size`（新 API 1 起、p=0 归一化为 1；one-api 0 起且忽略 size、裸数组；Veloera 0 起但尊重 size —— 注释 keyManagement.ts:60-72） |
| `/api/token/` | POST | 创建令牌（`{name, remain_quota, unlimited_quota, expired_time, allow_ips, model_limits_enabled, model_limits, group}`） | keyManagement.ts:229-260 |
| `/api/token/{id}` | GET/PUT/DELETE | 单令牌读改删 | keyManagement.ts:270, :290-330 |
| `/api/user/models` | GET | 下游可用模型清单 | keyManagement.ts:152 |
| `/api/user/self/groups` | GET | 用户分组与倍率 | keyManagement.ts:171 |
| `/api/group` | GET | 站点分组列表 | keyManagement.ts:209 |
| `/api/pricing` | GET | 模型定价（公开） | default/modelPricing.ts:11 |
| `/api/channel/*` | GET/POST/PUT/DELETE | **管理员**渠道管理（需管理员密钥） | channelManagement.ts（`/api/channel/`、`/api/channel/{id}/status`、`/api/channel/search?keyword=`、`/api/channel/multi_key/manage`） |
| `/api/notice` | GET | 站点公告 | newApi.ts 适配器 |

**自动签到（`src/services/checkin/`）**：
- 读回：`GET /api/user/checkin?month=YYYY-MM` → `stats.checked_in_today`、`stats.records[].checkin_date/amount`（`providers/newApiProtocol.ts:505-530`）；兼容 `GET /api/user/check_in_status`（registry.ts:377）。
- 提交：`POST /api/user/checkin`，body `"{}"`（`providers/newApi.ts:189-195`；协议注释 :548 "GET 读、POST 写"）。
- 可用性：`/api/status` 的 `checkin_enabled | check_in_enabled | enable_checkin`（accountBootstrap.ts `fetchSupportCheckIn`）。
- 路径可覆盖：fork 可改名（注释举例 `ultrarouter.org` 用 `/api/user/daily-9f3k`），account 级 `checkIn` 覆盖存储（registry.ts: `supportsRouteOverride: true`）。
- Veloera：同路径，但头需 `Veloera-User` + `New-API-User` + `User-id` 三件套（veloera.ts 适配器）。
- Wong：`POST /api/user/checkin`（`variants/wong.ts:22`）；xingya 独立协议。
- Turnstile：首轮失败且文案含 turnstile 时，走 `newApiTurnstile.ts`（:60-115）用扩展页面上下文重放同路径 POST（body `"{}"`，补 `Pragma` 与用户ID头）；`facebook`/`daigua` 等站点另有 `turnstile_token` 参数名（daigua.ts:141）。
- 签到状态机：状态回读失败→`temporary_failure`/`needs_login`（`checkin/statusObservation.ts`），重试策略、`skipReason` 分类（`providers/registry.ts` 中每站点方法的 `feedbackStatusRoutes`）。

**Sub2API 适配（`apiService/sub2api/`）**：见第 4/5 节汇总；要点：
- 端点常量（`type.ts:33-47`）：`/api/v1/auth/me`、`/api/v1/auth/login`、`/api/v1/auth/logout`、`/api/v1/auth/refresh`、`/api/v1/settings/public`、`/api/v1/user/aff`、`/api/v1/keys`、`/api/v1/announcements`、`/api/v1/groups/available`、`/api/v1/groups/rates`、`/api/v1/usage/stats`。
- 响应 envelope：`{code, message, data}`，`code===0` 成功；分页 `{items,total,page,page_size,pages}`。
- JWT 拒绝码集合（用于刷新判定）：`UNAUTHORIZED/INVALID_AUTH_HEADER/EMPTY_TOKEN/TOKEN_EXPIRED/INVALID_TOKEN/USER_NOT_FOUND/USER_INACTIVE/TOKEN_REVOKED`（`type.ts:13-22`）。
- 管理员渠道管理（`managedSites/providers/sub2api/index.ts:30-31`）：`GET /api/v1/admin/accounts`、`GET /api/v1/admin/accounts/data`，分页 `page`/`page_size=100`，认证头 `x-api-key: <adminToken>`；命中 step-up 时返回 `STEP_UP_ADMIN_API_KEY_FORBIDDEN`（:33-38）。
- 管理资源行字段：`name/platform/status/baseURL/key/supportedModels/concurrency/priority/notes`（`constants/sub2api.ts:74-84`）。

**反爬/健壮性**：
- 阿里云 WAF 挑战识别：`meta[name="aliyun_waf_aa"|"aliyun_waf_bb"]` DOM/HTML 双通道（`services/protectionBypass/aliyunWaf.ts:1-40`）。
- `tempWindowFetch`：在真实浏览器临时窗口/标签上下文内发请求，复用 Cookie 与浏览器指纹（`utils/browser/tempWindowFetch.ts`），标题探测亦走此通道抗 WAF 缓存。
- 429：读取 `Retry-After`（`apiTransport/compatibilityResponse.ts:76-86`、`request.ts:470`）；站点级请求租约与退避（`siteRequestLimiter.ts`）。
- Header 覆写：`headerOverrides.ts`（UA 定制，:215-305）。
- 存在 `securityVerification`、`verification`、`ProtectionBypass` 独立子系统；对 Cloudflare/阿里盾只做"识别+提示"，不做破解。

**存储格式**：扩展 IndexedDB/LevelDB 存储键 `site_accounts`（数组），字段 `{id, site_name, site_url, site_type, health, exchange_rate, account_info:{id, username, access_token}, cookieAuth:{sessionCookie}, login:{credentials:{username,password}}, checkIn, tagIds, notes, disabled, ...}`（`types/index.ts:243-330`）；WebDAV 远端备份（`services/webdav/`）；导入导出 JSON（`services/importExport/`）。

**局限**：无本地 DB/文件发现；无计费审计；价格仅照抄 `/api/pricing`；模型真伪不验证；管理端渠道管理需要用户手动填管理员密钥；sub2api 管理 API 仅用于渠道同步，不读取站内订阅账号池。

---

### 2.2 metapi（cita-777/metapi，v1.4.0）

**用途与架构**：把自己在各站注册的账号聚合成"一个 API Key、一个入口"。单体 Fastify 服务（默认端口 4000，`src/server/config.ts:115`）+ Vite Web + Electron 桌面壳；`src/server/proxy-core/` 为统一反代，`src/server/services/platforms/` 为各面板适配器。

**Panel 识别**（`src/server/services/platforms/`）：
- 入口 `detectPlatform(url)`（`index.ts:37-72`）：① URL hint（`shared/platformIdentity.js` detectPlatformByUrlHint，含官方域名/路径规则）→ ② 标题规则 `detectPlatformByTitle`（`titleHint.ts`，GET `/`，只认 `text/html`，5s 超时，失败重试一次；正则与 all-api-hub 相同，另有 `\bvo[-_ ]?api\b`、`\bsuper[-_ ]?api\b`、`\brix[-_ ]?api\b`、`\bneo[-_ ]?api\b`、`wong公益站` 均归 new-api，:19-31）→ ③ **适配器顺序探测**（specific-first）：OpenAI, Codex, Claude, Gemini, Gemini-Cli, Antigravity, CliProxyApi, OrcaRouter, CheaperInference, AnyRouter, DoneHub, OneHub, Veloera, NewApi, Sub2Api, OneApi（`index.ts:27-44`）。
- `titleFirstPlatforms = {anyrouter, done-hub, one-hub, veloera, sub2api}`：标题命中这些即直接采用，不再跑探测（:46-52）。
- `new-api`: `GET /api/status` → `success===true && typeof data.system_name === 'string'`（`newApi.ts:19-25`）。
- `one-api`: `GET /api/status` → `success===true && !data.system_name`（`oneApi.ts:48-54`）——与 new-api 互斥互补。
- `veloera`: `system_name` 含 "veloera" 或 `version` 含 "veloera"（`veloera.ts:11-19`）。
- `one-hub` / `done-hub` / `anyrouter`: URL 包含 `onehub|one-hub` / `donehub|done-hub` / `anyrouter`（`oneHub.ts:6`、`doneHub.ts:7`、`anyrouter.ts:6-9`）。
- `sub2api`（`sub2api.ts:613-706`，含 `detectPrimaryUrl` 候选 base 探测）：
  - `GET /api/v1/auth/me` → envelope 命中：`code` 为 `UNAUTHORIZED|API_KEY_REQUIRED`，或 `message` 含 `authorization header is required|api key is required`，或 `code===0 && 'data' in body`；
  - fallback `GET /v1/models` 同 envelope；
  - fallback `GET /` HTML title `/\bsub2api\b/i`；
  - `redirect: 'manual'`（防重定向伪造），5s 超时。
- 其它：`orcarouter` / `cheaperinference` 仅按 URL hint；`cliproxyapi`、`openai`、`claude` 等按域名/路径（`platformIdentity.js`）。

**登录与鉴权**：账户凭据四模式（`extraConfig.credentialMode`）：`token`（系统访问令牌）、`apikey`（sk- 下游 Key，只能做反代不能签到）、`session`（Cookie/会话）、`password`。
- new-api 系：`POST /api/user/login {username,password}`；cookie 会话或 access token 二选一；用户ID头按平台补（New-Api-User / Veloera-User / 自定义，`newApi.ts:742-1046` 多分支）；401 自动用保存的密码/刷新令牌重登（`balanceService.autoRelogin`）。
- sub2api（`sub2api.ts:779-905`）：`POST /api/v1/auth/login {email, password}` → `{code:0, data:{access_token, refresh_token, expires_in, user}}`；持久化 `extraConfig.sub2apiAuth = {refreshToken, tokenExpiresAt}`（`accountExtraConfig.ts:229`）；401 时经 `POST /api/v1/auth/refresh` 自动轮换（`sub2apiRefreshSingleflight.ts`）；TOTP 挑战明确报"该账号启用两步验证，请关闭 2FA 或改用 Session"。
- 会话凭据模式要求 `accessToken` 非空且 `credentialMode!=apikey`（`checkinDetectionService.ts:26-29`）。

**拉取的数据与端点**：
- 余额：`/api/user/self`（quota/used_quota/group；Veloera/one-api/sub2api 各自归一化，`veloera.ts getBalance` 除 1000000、done-hub 除 500000、sub2api 用 `/api/v1/auth/me` 的 USD balance）。
- 令牌：`/api/token/?p=0&size=100` + `/api/token/{id}`（`newApi.ts:1378-1420`）；one-api 创建 payload `{name, unlimited_quota, expired_time, remain_quota, allow_ips, model_limits_enabled, model_limits, group}`（`oneApi.ts:20-45`）；sub2api `/api/v1/keys` + `/api/v1/api-keys` 双路径兼容（`sub2api.ts:468, :1121`）。
- 分组/模型：`/api/user/self/groups`、`/api/user_group_map`（one-hub，返回 `{group: ratio}`，`oneHub.ts:57-75`）、`/api/available_model`（one-hub 模型价格字典，`oneHub.ts:32-55`）、`/api/user/models`、`/v1/models`。
- 订阅（sub2api）：`GET /api/v1/subscriptions/summary`，fallback `/api/v1/subscriptions/active`（`sub2api.ts:268-290`）；归一化为 `SubscriptionSummary{activeCount,totalUsedUsd,subscriptions[{groupName,dailyUsedUsd,dailyLimitUsd,weekly*,monthly*,expiresAt}]}`（`base.ts:12-30`）。
- 签到：`checkinService.ts` + `checkinPresets/`：内置目录覆写新 API 官方路径；`catalogue.ts` 收录站点专属 `statusPath/claimPath`（如 `/api/v1/user/checkin`、`/api/v1/checkin/status`、`/api/v1/redeem/checkin[/status]`、`/api/checkin[/status]`，:244-290）；`forkPresets.ts` 收录 fork 路径（`/api/v1/user/daily-checkin`、`/api/v1/user/checkin` 等，:193-222）；`manualPresets.ts` 收录 sub2api 系站点（如 `/api/v1/user/checkin/status`、`/api/v1/daily-checkin`、`/api/v1/checkin`，:109-139）；预设需会话凭据。
- 公告：`/api/notice`（new-api）、`/api/v1/announcements?page=1&page_size=100`（sub2api，:1030）。
- 管理面：`adminSnapshotStore.ts` 缓存管理员面数据（渠道/用户快照），供给渠道恢复探测（`channelRecoveryProbeService.ts`）。

**存储**：SQLite `DATA_DIR/hub.db`（默认 `./data/hub.db`；`DB_TYPE` 可选 sqlite/mysql/postgres）；表 `sites(url, platform, api_key, proxy_url, checkin_detection...)`、`accounts(site_id, username, access_token, api_token, balance, quota, extra_config, oauth_*)`、`account_tokens(account_id, name, token, token_group, value_status, source)`（`src/server/db/schema.ts:4-100`）。凭据字段 AES-256-GCM 加密（`accountCredentialService.ts:1-45`），密钥 = `ACCOUNT_CREDENTIAL_SECRET || AUTH_TOKEN || 'change-me-admin-token'`（`config.ts:70-78`）。**注意：默认配置下密钥可预测**。鉴权 `AUTH_TOKEN` 默认 `change-me-admin-token`。

**反爬/健壮性**：站点级代理 `siteProxy.ts`；`newApiShield.ts` 内含**阿里云 ESA 浏览器挑战求解**（`solveNewApiAcwScV2`、`isAliyunEsaBrowserChallenge`）与带 shield cookie 重试 `fetchJsonWithShieldCookieRetry`；L1 缓存屏蔽 429；后台任务限流；模型刷新批次 3 并发。

**局限**：不做同机发现；不读面板 DB；价格/倍率仅从面板公开 API 抄录；无模型真伪/计费审计；签到预设靠人工维护的路径表 + 探测，覆盖率有限。

---

### 2.3 nervecenter（NerverDevs/nervecenter）——**重要否证**

- `main` 分支内容 = **CLIProxyAPI v8 fork**（`go.mod: module github.com/router-for-me/CLIProxyAPI/v8`）+ 营销落地页（`web/src/pages/Landing.tsx`、`web/src/lib/messages.landing.ts`、`web/src/components/landing/ConsolePreview.tsx`）。另一分支 `cpa-main` 是纯 CLIProxyAPI。
- 落地页宣称能力（`messages.landing.ts:15,39,46,58`）：把 new-api/sub2api 账号接入；余额、Key、倍率、用量、告警（邮件/Telegram/Webhook）；"带验证码的站点也能在面板自己的登录页上完成接入"（即托管式浏览器登录，非自动化破解）；"读取你在每个站点的分组倍率与模型价格，换算实际单价；倍率一变就通知"。
- **仓库内没有任何面板探测/登录/读数据实现**（全仓 grep `/api/user/self`、`/api/v1/auth/me`、`/api/status` 均无命中）。账号管理中心是闭源 SaaS（nvcenter.cc）。
- 对本项目的价值：① 证明"余额/倍率/用量集中管理 + 倍率变化告警"是已被市场验证的需求；② 它本体是 CLIProxyAPI 发行版——**同机发现清单中要纳入 CLIProxyAPI/CPA 类本地代理**（其 `config.yaml` 与 `auths/` 目录持有各上游账号 OAuth 令牌，`internal/auth/{claude,codex,copilot,gemini,antigravity}` 等）。

---

### 2.4 newapi-lens（Al-assad/newapi-lens）——补充样本（macOS）

- 仅支持 new-api；SwiftUI 菜单栏应用。
- 端点（`newapi-lens/Core/Networking/NewAPIClient.swift`）：
  - `GET /api/status`（免鉴权）→ `quota_per_unit, display_in_currency, quota_display_type, system_name`（:33-47）；
  - `GET /api/user/self` → `{id, username, quota, used_quota, group}`（:51-67）；
  - `GET /api/log/self?type=2&start_timestamp=&end_timestamp=&p=&page_size=100`（:110-131）分页遍历直到空页；
  - `GET /api/log/self/export`（CSV 导出，:220-290）。
- 鉴权：用户手动填 `host + token + userID`；请求头 `Authorization: Bearer <token>` + `New-Api-User: <userID>`（:175, :262）。
- 持久化：`UserDefaults`（macOS 上即 `~/Library/Preferences/<bundle-id>.plist`），**host/token/userID 明文存储**（`Core/State/LensStore.swift:362-400`）。
- 健壮性：`RequestPacer` actor——429 时读 `Retry-After`，否则本地退避（日志页 15s 起、其它 5s 起，指数 ×2，上限 120s），每 5 页成功日志后主动停 2s（:566-660）。
- 局限：单面板；无签到、无价格对比；无本地发现。

---

### 2.5 astrbot_plugin_relay_checkin——签到路径探测样本（Python）

- 目标：new-api / Veloera 系每日签到，**明确不做人机校验绕过**（被 Cloudflare 拦截 → 提示改 Cookie 模式）。
- 凭据三模式：`token`（系统访问令牌，非 sk-）/`password`/`cookie`。
- 请求头（`main.py:438-452`）：`User-Agent` Chrome126、`Accept-Language: zh-CN`、`Referer: <base>/`；`Authorization: <裸 token>`（Veloera 只认裸 token）；**UID 头一次全带**：`New-Api-User, Veloera-User, new-api-user, VoApi-User`。
- 登录：`POST /api/user/login {username,password}`，会话 Cookie 保留在 aiohttp jar（:480-500）。
- 额度单位：`GET /api/status` → `data.quota_per_unit`（默认 500000 = $1，:502-515）。
- 信息：`GET /api/user/self` → `{quota, used_quota, username, id}`（缺 uid 时回填，:517-537）。
- **签到路径探测链**（:49-55）：`POST /api/user/check_in`（Veloera 及多数二开）→ `/api/user/checkin`（new-api 官方）→ `/api/user/clock_in` → `/api/user/sign_in`；body `{}`；逐个探测，404 继续，命中 `success` 字段为止（:539-590）。
- 状态分类正则：已签 (`今日已签|已经签到|already|duplicate`)、未启用、未登录/无效 token、缺 UID 头、Turnstile/验证码、Cloudflare（`just a moment|cf_chl_opt|__cf_bm|challenge-platform|...`，:71-80）。
- 存储：AstrBot 插件数据目录 JSON（用户级隔离）。

---

### 2.6 Wei-Shaw/sub2api（面板本体，暴露面参照）

**认证模型**：
- 用户面：JWT（`Authorization: Bearer`），`middleware/jwt_auth.go` 拒绝码见 §2.1。
- 管理面：`middleware/admin_auth.go:27-95` 支持两种——`x-api-key: <admin-api-key>` 或管理员 JWT。Key 前缀：旧版 `admin-`（`service/domain_constants.go:761`），新版受限 Key `adm_sc_`（scoped admin key，含 `users.read`、`subscriptions.read` 等 scopes，`pkg/adminaccess`）。
- 敏感操作 step-up：`middleware/step_up.go`（TOTP 二次验证授权窗口；开关 `step_up_enabled` 默认关闭）。
- 登录限流（`routes/auth.go:36-70`）：login 20/min、register 5/min、refresh 30/min、forgot-password 5/min、send-verify-code 5/min，Redis 故障 fail-close。

**暴露面端点（节选，全部实测于 route 注册代码）**：

| 层 | 端点 | 说明 |
|---|---|---|
| 公开 | `POST /api/v1/auth/login`、`/login/2fa`、`/refresh`、`/register`、`/forgot-password` | email+password → `{code:0,data:{access_token,refresh_token,expires_in,user}}` |
| 公开 | `GET /api/v1/settings/public` | site_name、OAuth/Turnstile/TOTP 开关、api_base_url |
| 用户 | `GET /api/v1/auth/me` | 身份+余额 |
| 用户 | `GET /api/v1/user/profile`、`/user/aff`、`/user/platform-quotas` | 资料/邀请/平台配额 |
| 用户 | `GET/POST/PUT/DELETE /api/v1/keys` | API Key 全生命周期（key 值在列表返回） |
| 用户 | `GET /api/v1/groups/available`、`/groups/rates` | 可用分组与倍率 |
| 用户 | `GET /api/v1/channels/available` | 可用渠道（含模型信息） |
| 用户 | `GET /api/v1/usage`、`/usage/stats`、`/usage/errors`、`/usage/dashboard/{stats,trend,models,snapshot-v2}` | 用量/错误/仪表盘（重查询单独限流） |
| 用户 | `GET /api/v1/subscriptions`、`/subscriptions/active`、`/subscriptions/progress`、`/subscriptions/summary` | 订阅（拼车套餐）状态与进度 |
| 用户 | `GET /api/v1/channel-monitors`、`/channel-monitor-v2/*` | 渠道监控（只读） |
| 管理员 | `GET /api/v1/admin/accounts`（分页） | **订阅账号池列表**：平台(claude/openai/gemini/grok/antigravity)、状态、schedulable、并发、优先级、分组 |
| 管理员 | `GET /api/v1/admin/accounts/{id}`、`/{id}/stats`、`/{id}/usage`、`/{id}/today-stats`、`/usage/batch`、`/today-stats/batch` | 单账号/批量统计 |
| 管理员 | `POST /api/v1/admin/accounts/{id}/{test,refresh,reset-quota,clear-rate-limit,set-schedulable}`、`/batch-refresh`、`/batch-clear-error` | 账号运维（触发上游请求） |
| 管理员 | `GET /api/v1/admin/accounts/upstream-billing-rates` | **上游计费率**（计费审计相关） |
| 管理员 | `POST /api/v1/admin/accounts/upstream-billing-probe/batch`、`/accounts/{id}/upstream-billing-probe` | 上游计费探测（批量/单账号） |
| 管理员 | `GET /api/v1/admin/accounts/data` | **导出上游凭证原文（OAuth/refresh token）——step-up 2FA 门控**（`routes/admin.go:422-423`） |
| 管理员 | `POST /api/v1/admin/accounts/{generate-auth-url,exchange-code,cookie-auth,...}` | OAuth 账号接入 |
| 管理员 | `GET/POST /api/v1/admin/subscriptions`、`/{id}/progress`、`/assign`、`/bulk-assign`、`/bulk-action`、`/{id}/{extend,reset-quota,revoke,restore}` | 订阅管理 |
| 管理员 | `GET /api/v1/admin/users`、`/groups`、`/channels`、`/settings`、`/backup`、`/ops/*` | 用户/分组/渠道/系统设置 |

**部署形态**：PostgreSQL（DATABASE_HOST/PORT/USER/PASSWORD/DBNAME，默认端口 5432、库名/用户 `sub2api`）+ Redis（6379）；应用端口 8080；数据卷 `/app/data`；compose 默认 `AUTO_SETUP=true`（`deploy/docker-compose.standalone.yml:12-60`）。前端 Vue（`frontend/`），路由 `/admin/accounts`、`/admin/settings`、`/keys`、`/model-plaza`、`/usage`、`/redeem`（`accountSiteDefinitions/definitions.ts:1090-1118` 引用）。

---

## 3 面板类型识别指纹汇总表

> 顺序即推荐探测顺序（先用无副作用公开端点，再用受保护端点的 401 envelope，最后才发认证请求）。

| # | 探测路径 | 方法/凭证 | 命中条件（精确） | 判定 | 出处 |
|---|---|---|---|---|---|
| 1 | `/` | GET（无） | `<title>` 匹配 `\bnew[-_ ]?api\b` / `\bone[-_ ]?api\b` / `\bsub2api\b` / `\bVeloera\b` / `\bone[-_ ]?hub\b` / `\bdone[-_ ]?hub\b` / `\bany\s*router\b` / `\bvo[-_ ]?api\b` / `\bsuper[-_ ]?api\b` / `\brix[-_ ]?api\b` / `\bneo[-_ ]?api\b` | 对应类型 | all-api-hub `definitions.ts:189`; metapi `titleHint.ts:19-31` |
| 2 | `/api/status` | GET（无） | `success===true`；`typeof data.system_name==='string'` → **new-api**；无 `system_name` → **one-api** | new-api / one-api 二分 | metapi `newApi.ts:19`, `oneApi.ts:48` |
| 3 | `/api/status` | GET（无） | `data.system_name` 或 `data.version` 含 `veloera` | Veloera | metapi `veloera.ts:11-19` |
| 4 | `/api/status` | GET（无） | 存在 `data.rix_version_message` / `data.rixapi_license_type` / `data.rix_license_enabled` | Rix-API | all-api-hub `detectSiteType.ts:301` |
| 5 | `/api/status` | GET（无） | 存在 `data.ShellApiLogOptimizerEnabled`（boolean）；辅助 `CustomThemeConfig`/`CustomDarkThemeConfig`/`CustomAppList` | Shell-API（白标） | all-api-hub `detectSiteType.ts:309` |
| 6 | `/api/status` | GET（无） | `data.checkin_enabled`/`check_in_enabled`/`enable_checkin` 存在；`quota_per_unit`（默认 500000）；`price`/`stripe_unit_price`/`PaymentUSDRate` | 新 API 系 family 佐证（保持与 2 相同的类型判定） | all-api-hub `accountBootstrap.ts:38-110` |
| 7 | `/api/user/info` | GET（无） | HTTP 200 且 `code===0` 且 `data` 含 `basicBalance` 或 `bindBalance` | VoAPI v2 | all-api-hub `detectSiteType.ts:34,253-270` |
| 8 | `/api/v1/auth/me` | GET（无，credentials omit） | HTTP 401 + JSON 体**恰为** `{code:"UNAUTHORIZED", message:"Authorization header is required"}`（两键） | **Sub2API** | all-api-hub `detectSiteType.ts:212-231` |
| 9 | `/api/v1/auth/me` | GET（无） | `code ∈ {UNAUTHORIZED, API_KEY_REQUIRED}` 或 `message` 含 `authorization header is required` / `api key is required`；或 `code===0 && data` 存在 | **Sub2API**（宽松变体） | metapi `sub2api.ts:659-690` |
| 10 | `/v1/models` | GET（无） | 同 #9 的 envelope | Sub2API fallback | metapi `sub2api.ts:691-694` |
| 11 | `/api/user/self` | GET（Cookie，故意缺用户ID头） | 报错文案含某 fork 的兼容头名（`New-API-User`/`Veloera-User`/`X-Api-User`/`Rix-Api-User`/`neo-api-user`/`voapi-user`） | 对应 fork | all-api-hub `detectSiteType.ts:186-212` |
| 12 | URL 字符串 | — | host/path 含 `anyrouter` / `onehub` / `donehub` / `sub2api`；或专有域名（apiyi.com、laozhang.ai、agentrouter.org、hubway.cc、loxo.cc 等） | 对应类型 | metapi `anyrouter.ts` 等；all-api-hub `identifiers.ts` |
| 13 | `POST /api/user/checkin`（探测时用 GET 更安全） | GET/POST | 200 且 `success` 字段存在（404→该签名不存在） | 新 API 系签到可用性 | relay_checkin `main.py:539-590` |

**类型互通**：metapi 的别名归一化把 `wong-gongyi/vo-api/super-api/rix-api/neo-api → new-api`（`platformIdentity.js:1-38`）；all-api-hub 保留独立类型但共用 newApiFamily 适配器。

---

## 4 程序化登录+读数据的最小可用端点集（按面板类型）

### 4.1 New-API / One-API / Veloera / OneHub / DoneHub（新 API 系通用）

```
从未认证 → 登录 → 读数据 的最短路径：

[0] 探测（无副作用）
  GET  /api/status                     # 判型 + quota_per_unit + checkin_enabled + version
  GET  /                             #（可选）title 判 fork

[1] 登录（三选一）
  A. 用户名/密码（new-api ≥ 支持密码登录的部署）
     GET  /api/status                  # password_login_enabled / turnstile_check / password_login_encryption_enabled
     GET  /api/user/login/encryption-key   # 可选：{kid, public_key}
     POST /api/user/login              # {username, password} 或 {password_encrypted, encryption_key_id}
  B. 系统访问令牌（最稳，绕开登录限流/人机）
     —— 直接进 [2]，头 Authorization: Bearer <token>（Veloera 用裸 token）
  C. Cookie 会话（登录页人工过验证后复制）

[2] 身份与余额（认证）
  GET  /api/user/self                  # 头：Authorization: Bearer <token> + New-Api-User: <id>
                                       # 返回 id/username/quota/used_quota/group/github_id/linux_do_id

[3] 令牌（API Key）读取
  GET  /api/token/?p=1&size=100        # new-api：p 从 1 起；one-api：p 从 0 起且忽略 size、返回裸数组；
                                       # Veloera：p 从 0 起但尊重 size。逐页直到空。
  GET  /api/token/{id}                 # 单条
  POST /api/token/                     # 创建：{name, remain_quota, unlimited_quota, expired_time,
                                       #          allow_ips, model_limits_enabled, model_limits, group}
  PUT  /api/token/  {.., id}           # 更新；DELETE /api/token/{id}

[4] 用量
  GET  /api/log/self?type=2&start_timestamp=<s>&end_timestamp=<s>&p=1&page_size=100&group=
                                       # 返回 {items:[{created_at,token_name,model_name,quota,prompt_tokens,
                                       #   completion_tokens,...}], total, page, page_size}
  GET  /api/log/self/stat?<同时间参数>   # 今日/区间 quota 汇总（轻量）
  GET  /api/log/self/export             #（new-api 部署存在时）CSV 导出

[5] 分组/模型/价格
  GET  /api/user/models                # 下游可用模型名列表
  GET  /api/user/self/groups           # 用户分组 → {group: {ratio,...}}
  GET  /api/group                      # 站点分组名列表
  GET  /api/pricing                    # 公开：模型倍率/价格表（见 §6）
  GET  /api/available_model            # one-hub/done-hub 变体：{model: {price:{input,output,cache_read,...}}}
  GET  /api/user_group_map             # one-hub 变体：{group: ratio}

[6] 签到（可选）
  GET  /api/user/checkin?month=YYYY-MM              # 读：stats.checked_in_today / stats.records
  POST /api/user/checkin  body {}                   # 写
  # 变体路径探测顺序：/api/user/check_in → /api/user/checkin → /api/user/clock_in → /api/user/sign_in
  # 变体读回：GET /api/user/check_in_status

[7] 管理员（仅持管理员密钥时；all-api-hub ManagedSite）
  GET  /api/channel/?p=1&id_sort=true  # 渠道列表（含 key、base_url、groups、model_mapping）
  POST /api/channel/{id}/status        # 渠道测试
  GET  /api/channel/search?keyword=
  POST /api/channel/multi_key/manage   # 多密钥渠道
  GET  /api/user/                       # 用户管理（管理员）
```

注：Veloera 全部请求需额外头 `Veloera-User: <id>`（部分实现同时接受 `New-API-User`/`User-id`）；Rix-Api 用 `Rix-Api-User`；X-Api-User（V-API）、`neo-api-user`、`X-ModelFlare-User` 各自对应 fork。

### 4.2 Sub2API

```
[0] 探测（无副作用）
  GET  /api/v1/auth/me                 # 401 {code:"UNAUTHORIZED", message:"Authorization header is required"}
  GET  /                              # fallback：title \bsub2api\b
  GET  /api/v1/settings/public         # 公开：site_name、OAuth/Turnstile/TOTP 开关、api_base_url

[1] 登录
  POST /api/v1/auth/login              # {email, password}
                                       # → {code:0, data:{access_token, refresh_token, expires_in, user:{id,username,email}}}
  POST /api/v1/auth/login/2fa          # 开启 2FA 时（需动态码）
  POST /api/v1/auth/refresh            # {refresh_token} → 新 access_token（30/min 限流）

[2] 身份与余额
  GET  /api/v1/auth/me                 # 头 Authorization: Bearer <access_token> → {id, username, email, balance}

[3] Key
  GET  /api/v1/keys?page=1&page_size=100     # {items:[{id,key,name,status,quota,quota_used,expires_at,
                                             #   group:{id,name,rate_multiplier},ip_whitelist}]}
  POST /api/v1/keys                    # 创建：{name, group_id, quota, ip_whitelist, expires_in_days}
  PUT/DELETE /api/v1/keys/{id}         # status/expires_at/reset_quota

[4] 用量/分组/模型
  GET  /api/v1/usage/stats             # {total_requests,total_input_tokens,total_output_tokens,total_actual_cost}
  GET  /api/v1/usage?page=&page_size=  # 明细；/api/v1/usage/errors、/api/v1/usage/dashboard/*
  GET  /api/v1/groups/available        # 分组（含 rate_multiplier）
  GET  /api/v1/groups/rates            # 用户分组倍率
  GET  /api/v1/channels/available      # 可用渠道/模型
  GET  /api/v1/model-plaza             # 模型广场（价格/描述）
  GET  /api/v1/subscriptions[/active|/progress|/summary]   # 订阅套餐状态

[5] 管理员（x-api-key: <admin-api-key>）
  GET  /api/v1/admin/accounts?page=1&page_size=100   # 订阅账号池：平台/状态/并发/优先级/分组
  GET  /api/v1/admin/accounts/{id}                   # 详情
  POST /api/v1/admin/accounts/{id}/{test|refresh}    # 触发上游测试/刷新
  GET  /api/v1/admin/accounts/upstream-billing-rates # 上游计费率
  POST /api/v1/admin/accounts/upstream-billing-probe/batch   # 批量计费探测
  GET  /api/v1/admin/accounts/data                   # ★ 明文导出上游凭证（step-up 2FA 门控）
  GET  /api/v1/admin/subscriptions[?include_subscriptions=true]  # 订阅全量（bulk-action 等）
  GET  /api/v1/admin/users[/{id}]、/groups、/channels、/settings
```

### 4.3 VoAPI v2 / PM-API / PM-Plan（alt 家族）

```
VoAPI v2:  GET /api/user/info        # 公开返回 {code:0, data:{basicBalance, bindBalance,...}}（探测即读）
PM-API:    GET /api/status /api/me /api/tokens     # 两部署 pmcat.top / pap.pmcat.top 同契约异账户库
PM-Plan:   GET /api/me               # 签到状态回读（registry.ts: PmplanDailyCheckIn）
```

---

## 5 Sub2API 订阅账户暴露面

Sub2API 的"订阅账号"= Claude / OpenAI / Gemini / Grok / Antigravity 等**平台账号池**（拼车共享），相关面：

1. **账户池枚举（管理员）**：`GET /api/v1/admin/accounts`（`routes/admin.go:363-445`）返回每账号 `{name, platform, status(active/inactive/error), schedulable, concurrency, priority, supportedModels, baseURL, notes, 分组, 统计}`；`/accounts/data` 为全量导出（含 key 原文），受 `stepUpAuth` 中间件门控；若部署启用 scoped admin key（`adm_sc_`），还受 scope（如 `subscriptions.read`）限制。
2. **凭证面**：`POST /api/v1/admin/accounts/{id}/apply-oauth-credentials`、`/generate-auth-url`、`/exchange-code`、`/cookie-auth`（Claude/Gemini/Antigravity/Grok OAuth 接入与 cookie 登录）；账号刷新 `POST /:id/refresh` 会用保存的 refresh token 触上游。**凭证原文只在 step-up 导出和内部服务中出现**；普通账号列表应脱敏（代码上 `/data` 单独门控即是证据）。
3. **健康面**：`/accounts/{id}/test`（触发上游探测）、`/stats`、`/today-stats`、`/usage`、`/upstream-billing-rates`、`/upstream-billing-probe/*`、`/temp-unschedulable`、`/clear-rate-limit`、`/recover-state`、`/reset-quota` —— 该面板自带"上游计费探测"，是**面板侧计费审计能力的直接证据**（我们的检测器可从外部复核该费率）。
4. **用户侧订阅**：`/api/v1/subscriptions/summary`、`/active`、`/progress`（套餐配额日/周/月用量）；`/api/v1/user/platform-quotas`（按平台的额度）。
5. **渠道监控**：`/api/v1/channel-monitors`、`/channel-monitor-v2/{dimensions,snapshot,models,matrix,errors,users}`（用户只读）——暴露上游渠道健康状况。
6. **自动化对抗（fork/新版本出现）**：all-api-hub 实测到部分部署启用**浏览器 PoP 面板证明**：所有 `X-Panel-*` 协议——`X-Panel-Proof: ES256 JWT (typ "sub2api-panel-pop+jwt")`，claims 含 `htm/htu/bht(body hash)/ath(token hash)/iat/jti`，JWT 内 `cnf.jkt` 与本地 EC P-256 密钥绑定；`X-Panel-Time` 响应头做时钟校准；`X-User-UI-Request: 1` / `X-Admin-UI-Request: 1` 标记请求来源（`apiService/sub2api/auth/panelProofProtocol.ts:1-120`；错误码 `PANEL_PROOF_KEY_MISMATCH` / `PANEL_PROOF_BROWSER_KEY_MISSING` / `PANEL_PROOF_INDEPENDENT_SESSION_REQUIRED`）。当前 OSS 主干未包含该中间件（backend grep 无 `X-Panel-Proof`），判断为托管/定制部署特性。检测器遇到该信号时应回退到 UI 级会话或标记为"需浏览器态"。
7. **认证限流**：login 20/min、refresh 30/min、register 5/min（Redis fail-close）；管理员 x-api-key 走 `panelRateLimiter`（默认管理员豁免）。

---

## 6 模型/价格数据来源

| 数据 | 来源端点 | 结构 |
|---|---|---|
| new-api 系模型价格 | `GET /api/pricing`（公开） | `data: [{model_name, quota_type, model_ratio, completion_ratio, cache_ratio, cache_creation_ratio, model_price, enable_groups[], model_description, tags[], supported_endpoint_types[], owner_by}]` + `group_ratio`（metapi `modelPricingService.ts:207-285` 归一化 schema `PricingModel`） |
| one-hub/done-hub 模型价格 | `GET /api/available_model` | `{data: {model_name: {price: {input, output, input_cache_read, input_cache_write, type:"tokens"}, groups[], description, owned_by}}}`；metapi 换算为 `completion_ratio=output/input`、`cache_ratio=cache_read/input`（`modelPricingService.ts:288-345`） |
| 分组倍率 | `GET /api/user/self/groups`（用户）/ `/api/group`（站点）/ one-hub `/api/user_group_map` | `{group: ratio}` 或倍率对象 |
| 实际扣费参考 | `GET /api/log/self` 的 `quota` + `prompt_tokens/completion_tokens`；`/api/log/self/stat` 汇总 | 兑换率：`quota_per_unit`（默认 500000/USD），site 级 `exchange_rate` 另存 |
| Sub2API 价格 | `GET /api/v1/model-plaza`、`GET /api/v1/channels/available`（all-api-hub `sub2api/models/pricingCatalog.ts:9-19`）；用量实费 `/api/v1/usage/stats.total_actual_cost` | 渠道/分组 `rate_multiplier` |
| Sub2API 上游计费率 | `GET /api/v1/admin/accounts/upstream-billing-rates`（管理员） | 面板侧审计数据 |
| 币种/单价换算 | all-api-hub `services/amounts/`、`balance-semantics-audit`（.scratch） | 每站 `exchange_rate`（CNY/USD）+ quota 单位 |

**比价不可靠点**（各工具共同的盲区）：
- 只抄公开标价，不核实际输出 token 计费；`model_ratio` 单位与站点 `quota_per_unit` 组合才成立，站点改 `quota_per_unit` 时价格静默漂移。
- 分组倍率多层叠加（用户组 × 令牌组 × 渠道），工具一般取用户组一层。
- 不校验模型名与真实上游模型的一致性（改名/降级无检测）。

---

## 7 对本项目的启示

### 7.1 同机自动发现清单（端口、文件、DB、API 信号）

**A. HTTP 信号（无认证，宽容探）**

| 端口（默认） | 路径 | 命中判据 | 归属 |
|---|---|---|---|
| 3000（`PORT` 可改） | `GET /api/status` | `{success:true, data:{system_name:"...", version:"..."}}`（new-api）；无 `system_name`（one-api） | new-api / one-api |
| 3000 | `GET /api/status` | `data.version`/`system_name` 含 veloera | Veloera |
| 8080（`SERVER_PORT`） | `GET /api/v1/auth/me` | 401 `{code:"UNAUTHORIZED", message:"Authorization header is required"}` | **Sub2API** |
| 8080 | `GET /api/v1/settings/public` | `{code:0,data:{site_name,...oauth 开关}}` | Sub2API |
| 4000（metapi `PORT`） | `GET /healthz` / `GET /api/...` 首页特征 | metapi 自身面板（其 `/api/sites` 等自有路由） | metapi（聚合器） |
| 3000 | `GET /api/user/info` | `code===0 && data.basicBalance|bindBalance` | VoAPI v2 |
| 任意 | `GET /` 的 `<title>` | §3 #1 的正则表 | 全部白标 |
| 3000 | `GET /api/status` 或 `/` | `ShellApiLogOptimizerEnabled` / `rix_*` 字段 | Shell-API / Rix-API |

**B. 文件/DB（本机直读，第三方工具全都没做）**

| 面板 | 默认文件/DB | 关键内容 |
|---|---|---|
| new-api / one-api / Veloera / done-hub / one-hub（单体模式） | 工作目录 `one-api.db`（SQLite；`SQL_DSN` 可改路径/改 MySQL/Postgres，`common/database.go:66`）；`.env` | `channels.key`（渠道密钥，高价值）、`tokens.key`（下游 Key 在库里是 `sk-` 原文）、`users.access_token/quota`、`options` 表（管理员配置、`SystemName`、`ModelRatio`/`GroupRatio` JSON）、`logs` |
| sub2api | PostgreSQL（`DATABASE_HOST:_PORT` 默认 5432，库/用户 `sub2api`）；Redis 6379；`/app/data` 卷；`.env` | `accounts`（上游订阅账号凭证）、`api_keys`、`users`、`subscriptions`、`settings`（admin api key `admin-*`/`adm_sc_*` 存于设置表） |
| metapi（聚合器常说"自己也是中间件"） | `DATA_DIR/hub.db`（默认 `./data/hub.db`）；`.env` | `sites.api_key`、`accounts.access_token`、`account_tokens.token`（AES-256-GCM，默认密钥 `change-me-admin-token` 可解）、`sites.checkin_detection` |
| all-api-hub（浏览器扩展） | Chrome/Edge：`%LOCALAPPDATA%/<Browser>/User Data/<Profile>/Local Extension Settings/<ext-id>/`（LevelDB）；Firefox：`storage/default/moz-extension*`；WebDAV 备份 JSON | `site_accounts`：含每站 `access_token`、`sessionCookie`、登录账号密码、站点 URL/类型 |
| newapi-lens | macOS `~/Library/Preferences/<bundle-id>.plist`（UserDefaults） | `newapi-lens.accounts.v2`：host/token/userID 明文 |
| relay_checkin | AstrBot 数据目录插件 JSON | 站点 token/cookie |
| CLIProxyAPI / nervecenter / EasyCLIProxyAPI | `config.yaml` + `auths/*.json`（OAuth 凭证目录） | Claude/Codex/Gemini/Antigravity 等上游 OAuth 令牌文件 |
| 通用 | Docker Compose 文件、`.env`、Nginx/Host 配置、systemd unit、启动脚本 | 端口/DSN/管理员密钥/面板 URL |
| 通用 | 浏览器书签/历史中的 `/console/personal`、`/security#security-access`、`/admin/accounts`、`/model-plaza` URL | 面板实例与账户名线索 |

**C. 发现策略建议**
1. 端口扫描（3000/4000/8080/8000/9000 + 本机所有监听），对每个 HTTP 服务跑 §3 的探测链（公开端点优先，读到 title/版本即停）。容器场景从 `docker ps`/compose label 直接命名。
2. 文件系统扫描：`one-api.db`、`new-api.db`、`*.db`（含 `channels`/`tokens` 表的 schema 探测）、`hub.db`、`config.yaml`+`auths/`、`.env`（`SQL_DSN`、`DATABASE_*`、`AUTH_TOKEN`）、浏览器扩展存储目录（profile 枚举）。
3. DB 直读校验：SQLite 打开后按表名/列名判型（如 `channels`+`tokens`+`options` → 新 API 系；`api_keys`+`subscriptions`+`accounts`+`settings` → sub2api），并可交叉验证 HTTP 探测结论。
4. 进程/监听面：`docker ps --format`、`netstat -ano`/`ss -lntp`、进程 cmdline 含 `one-api`/`new-api`/`sub2api`/`metapi`/`cliproxyapi`。

### 7.2 要补齐的能力（第三方工具都没解决的）

1. **计费审计**：以面板 `/api/log/self` 的 `quota`+tokens 与 `/api/pricing` 倍率反算"应付"；再与余额变化、sub2api `usage/stats.total_actual_cost`、`upstream-billing-rates` 对账；检测 `quota_per_unit` 被改（价格漂移）、倍率暗调、日志缺失（有请求无日志）。
2. **模型真伪/身份验证**：各家只列 `/api/user/models` 的**声称**清单，不验证真实上游。检测器应做行为指纹（tool-call 支持、tokenizer 特征、知识截止、logit/采样指纹、长上下文表现）核验 `model_name` 与其宣称模型一致性；尤其针对中转站最常见的手法（`gpt-5.5`→`gpt-4o-mini`、Claude→低价模型、降智）。
3. **注入/夹带检测**：检查中转站响应中的系统提示注入、工具调用篡改、静默截断、缓存畸形；第三方工具完全不覆盖。
4. **凭证泄露面扫描（本机）**：数据库明文 Key（`sk-`）、扩展存储 token、`.env` 管理员密钥、`change-me-admin-token` 默认值、Postgres 弱口令；对发现结果只做掩码报告（敏感字段脱敏）。
5. **发现覆盖面**：面板识别扩展到 `ShellApiLogOptimizerEnabled`/`rix_*`/`ModelFlare`/`X-ModelFlare-User` 等白标信号；对启用 sub2api 浏览器 PoP（`X-Panel-Proof`）的部署给出显式"需浏览器态"结论而非误报失败。
6. **限速/礼貌策略**：新 API 系单页 100 条、`p` 从 1 起；one-api `p` 从 0 起裸数组；429 退避（lens 实测：日志 15s 起、5 页成功歇 2s）；Sub2API login 20/min、refresh 30/min——检测器应内建同等或更保守的节流。
7. **面板版本/ABI 差异表**：`/api/status` 的 `version`、`checkin_enabled` 字段名三变体、Veloera 头三件套、`month=YYYY-MM` 签到读回、`require_2fa` 与 login 加密开关——建议按本项目 §3/§4 建"指纹→能力"矩阵并持续回归。

---

## 附：关键文件索引（file:line）

**all-api-hub**（`.research/all-api-hub/`）
- 站点类型表：`src/services/accountSiteDefinitions/identifiers.ts:11-70`
- 类型定义/标题正则/路由：`src/services/accountSiteDefinitions/definitions.ts:189,195-198,202-214,819,873,1105,2097,2128,2408`
- 识别主流程：`src/services/siteDetection/detectSiteType.ts:42,186,212,253,301,309,435`
- 公开状态：`src/services/apiService/newApiFamily/default/accountBootstrap.ts:80,96,189,236`
- 日志/用量：`src/services/apiService/newApiFamily/default/accountData.ts:144,242,348,636`
- 令牌/模型/分组：`.../default/keyManagement.ts:60-72,89,152,171,190,209,229,270,290,323`
- 密码登录/加密：`src/services/apiService/newApiFamily/passwordLogin.ts`、`passwordEncryption.ts:32-100`
- 签到协议：`src/services/checkin/autoCheckin/providers/newApiProtocol.ts:505-575`、`newApi.ts:178-197`、`registry.ts:375-495`、`utils/.../turnstile`
- Sub2API 常量/管理面：`src/services/apiService/sub2api/type.ts:13-47`、`src/services/managedSites/providers/sub2api/index.ts:30-38,164-200`
- 浏览器 PoP：`src/services/apiService/sub2api/auth/panelProofProtocol.ts:1-120`
- 存储键：`src/services/core/storageKeys.ts:187-200`；账户结构：`src/types/index.ts:243-330`

**metapi**（`.research/metapi/`）
- 适配器顺序/标题优先：`src/server/services/platforms/index.ts:27-72`
- 标题规则：`src/server/services/platforms/titleHint.ts:19-31`
- 各探测：`platforms/newApi.ts:19-25`、`oneApi.ts:48-54`、`veloera.ts:11-19`、`sub2api.ts:613-706`
- sub2api 登录/订阅：`platforms/sub2api.ts:779-905`、`:268-290`
- 价格归一化：`src/server/services/modelPricingService.ts:207-345,396-405`
- 签到预设：`src/server/services/checkinPresets/{catalogue,forkPresets,manualPresets}.ts`
- DB/凭据：`src/server/db/schema.ts:4-100`、`src/server/services/accountCredentialService.ts:1-45`、`src/server/config.ts:67-120`

**sub2api**（`.research/sub2api/`）
- 用户路由：`backend/internal/server/routes/user.go`（全文）
- 管理路由：`backend/internal/server/routes/admin.go:363-445,692-711`
- 认证：`backend/internal/server/routes/auth.go:36-70`、`backend/internal/server/middleware/admin_auth.go:27-95`、`step_up.go`
- 部署：`deploy/docker-compose.standalone.yml`

**nervecenter**：`main`=CLIProxyAPI fork + `web/src/lib/messages.landing.ts`、`web/src/pages/Landing.tsx`（无面板实现）
**newapi-lens**：`newapi-lens/Core/Networking/NewAPIClient.swift:33-131,175,220,566-660`、`Core/State/LensStore.swift:362-400`
**relay_checkin**：`main.py:49-55,71-80,438-537,539-590`
