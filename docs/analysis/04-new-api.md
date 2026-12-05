# new-api 深度分析

> 目标：面向"同机部署的 AI 网关检测工具"的只读逆向分析。分析对象为离线克隆的源码（untracked 数据，未执行任何代码）。
> 所有结论均标注 `file:line`。行号基于本次克隆的 commit。

---

## 1. 项目身份 / 架构 / 端口

### 1.1 仓库身份（已核实）

| 项 | 值 |
|---|---|
| 克隆 URL | `https://github.com/Calcium-Ion/new-api.git` |
| commit SHA | `080997bf237508908ceac2f95b4721daa5c06b4e` |
| commit 时间 | `Thu Dec 3 18:34:34 2026 +0800`（作者 Calcium-Ion） |
| commit 标题 | `fix(relay): Claude 流开始输出后不再换渠道重试，上游 error 转给客户端 (#8550)` |
| 许可证 | **AGPL-3.0**（`LICENSE` 首行 `GNU AFFERO GENERAL PUBLIC LICENSE Version 3`） |
| Go module | **`github.com/QuantumNous/new-api`**（`go.mod:1`，注意不是 Calcium-Ion） |
| `VERSION` 文件 | 仓库内存在但**为空**（0 字节）；默认 `common/constants.go:14` `var Version = "v0.0.0"`。Docker 构建用 `-ldflags "-X 'github.com/QuantumNous/new-api/common.Version=$(cat VERSION)'"` 注入（`Dockerfile`），运行期也可用 `VERSION` 环境变量覆盖（`common/init.go:35-38`）。**因此线上实例的真实版本应通过 `GET /api/status` 的 `version` 字段获取，而非源码 `VERSION` 文件。** |
| 维护者自述 | `common/init.go:27-28`：`Original Project: OneAPI by JustSong`，`Maintainer: QuantumNous` |

**要点**：这是 one-api（songquanpeng）的重度分叉，已重命名为 `QuantumNous` 命名空间下的模块，代码结构相对 one-api 已大幅重构（新增 `relaykit/`、`tokenkit/`、`pluginkit/`、`setting/`、`pkg/`、`service/` 等包，`model/` 保留 one-api 命名风格）。

### 1.2 顶层目录结构（`find . -maxdepth 2 -type d`）

```
.agents/  assets/  bin/  common/  constant/  controller/  docs/  dto/
e2e/  electron/  i18n/  logger/  middleware/  model/  oauth/  pkg/
pluginkit/  plugins/  relay/  relaykit/  router/  service/  setting/
tokenkit/  types/  web/            (web/src, web/public = 前端 Vite 工程)
main.go  Dockerfile  docker-compose.yml  docker-compose.dev.yml  .env.example
```

- `model/` — GORM 模型 + 数据访问（`channel.go` `ability.go` `token.go` `user.go` `log.go` `redemption.go` `task.go` `prefill_group.go` …）
- `setting/` — 运行时可热更新的配置对象（`ratio_setting/` 倍率、`operation_setting/`、`billing_setting/`、`system_setting/`）
- `relay/` — 数据面（各家上游适配 `relay/channel/<provider>/`）
- `service/` — 业务逻辑（计费 `text_quota.go`、`quota.go`、错误处理 `relay_error.go`、`channel.go`）
- `router/` — 路由注册（`api-router.go` `channel-router.go` `relay-router.go` `plugin-router.go` …）
- `web/` — 内嵌前端（`//go:embed web/dist`，`main.go:45-46`）

### 1.3 端口 / 监听

| 项 | 值 | 证据 |
|---|---|---|
| 默认端口 | **3000** | `common/init.go:19` `Port = flag.Int("port", 3000, "the listening port")` |
| 覆盖方式 | `--port <n>` 或 `PORT` 环境变量（后者优先于 flag） | `main.go:235-238` |
| 监听地址 | `HOST` 为空则 `0.0.0.0`（`net.JoinHostPort("", "3000")`） | `main.go:200,241` |
| pprof | `ENABLE_PPROF=true` 时额外监听 **8005** | `main.go:201-205` |
| 日志目录 | `--log-dir`，默认 `./logs`（docker-compose 传 `/app/logs`） | `common/init.go:22`，`docker-compose.yml` `command: --log-dir /app/logs` |
| 进程名/二进制 | `newapi`（帮助文本 `Usage: newapi ...`） | `common/init.go:29` |

### 1.4 健康检查指纹（对检测工具最关键）

`docker-compose.yml` 内置健康检查即为最可靠的指纹：

```yaml
healthcheck:
  test: ["CMD-SHELL", "wget -q -O - http://localhost:3000/api/status | grep -o '\"success\":\\s*true' || exit 1"]
```

即：`GET /api/status` → `{"success":true,...}`。该接口**无鉴权**（`router/api-router.go:30`）。
`/api/status` 响应含以下高特征字段（`controller/misc.go:51-133`）：`version`、`start_time`、`system_name`（默认 `"New API"`，`common/constants.go:15`）、`quota_per_unit`、`usd_exchange_rate`、`setup`、`HeaderNavModules`、`SidebarModulesAdmin`、`display_in_currency`、`quota_display_type`。

补充指纹：`GET /api/setup` 无鉴权，返回 `{"success":true,"data":{"status":true}}`（已初始化）或含 `root_init`/`database_type`（`controller/setup.go:27-44`）。

---

## 2. 部署与数据位置（同机发现：默认端口 / SQLite 路径 / env / 容器卷）

### 2.1 docker-compose.yml（官方推荐形态）

`docker-compose.yml` 要点：

- 服务名/容器名 **`new-api`**，镜像 `calciumion/new-api:latest`，`restart: always`
- 端口映射 **`"3000:3000"`**
- 卷：**`./data:/data`**（宿主 `./data`）、**`./logs:/app/logs`**
- 环境变量（默认给出）：
  - `SQL_DSN=postgresql://root:123456@postgres:5432/new-api`（默认走 PostgreSQL 容器）
  - `REDIS_CONN_STRING=redis://:123456@redis:6379`
  - `TZ=Asia/Shanghai`、`ERROR_LOG_ENABLED=true`、`BATCH_UPDATE_ENABLED=true`、`NODE_NAME=new-api-node-1`
- 附带容器：`redis`（`redis-server --requirepass 123456`）、`postgres`（`POSTGRES_USER=root` / `POSTGRES_PASSWORD=123456` / `POSTGRES_DB=new-api`，卷 `pg_data`）
- 被注释的备选：`mysql:8.2`（`MYSQL_ROOT_PASSWORD=123456`、`MYSQL_DATABASE=new-api`、`3306:3306`、卷 `mysql_data`）、`clickhouse`（`LOG_SQL_DSN=clickhouse://default:123456@clickhouse:9000/new_api_logs`，端口 `8123`/`9000`，卷 `clickhouse_data`）
- 网络 `new-api-network`（bridge）

### 2.2 SQLite 默认路径（关键）

```go
// common/database.go:66
var SQLitePath = "one-api.db?" + sqliteConcurrencyParams
// common/database.go:69
const sqliteConcurrencyParams = "_pragma=busy_timeout(30000)&_pragma=journal_mode(WAL)&_txlock=immediate"
```

**默认 SQLite 文件名为 `one-api.db`（沿用 one-api 命名，不是 `new-api.db`），且为相对路径 → 落在进程 CWD。**

- 覆盖方式：`SQLITE_PATH` 环境变量（`common/init.go:71-73`，`sqliteDSN()` 在无 query string 时自动附加 WAL/busy_timeout/txlock，`common/database.go:74-79`）
- `SQL_DSN=local` 或 `SQL_DSN` 未设置 → 使用 SQLite（`model/main.go:157-164`、`model/main.go:183-186`）
- 驱动：`github.com/glebarez/sqlite`（纯 Go，modernc.org/sqlite）（`model/main.go:16,164,182`）
- WAL 模式 → 同机发现时应同时找 **`one-api.db`、`one-api.db-wal`、`one-api.db-shm`**（WAL 里可能有尚未 checkpoint 的最新账单）

**不同部署形态下的 SQLite 落点：**

| 形态 | 文件绝对路径 |
|---|---|
| **Docker 官方镜像**（`Dockerfile` 末尾 `WORKDIR /data` + `ENTRYPOINT ["/new-api"]`） | **容器内 `/data/one-api.db`** |
| Docker 官方 compose（`./data:/data` 卷） | 容器内 `/data/one-api.db` ↔ **宿主 `<compose目录>/data/one-api.db`** |
| Docker 官方 compose（默认） | 走 `SQL_DSN=postgresql://...`，无 SQLite 文件（PG 数据在 `pg_data` 卷） |
| 裸二进制（如 `./new-api --port 3000`） | 启动时 CWD 下的 `./one-api.db` |
| systemd（仓库自带 `new-api.service`） | 由 service 文件的 `WorkingDirectory` 决定，通常 `/opt/new-api/one-api.db` |

> **关键**：`Dockerfile` 明确 `WORKDIR /data`（构建产物 `COPY --from=builder2 /build/new-api /`，`EXPOSE 3000`），因此容器内默认 CWD 是 `/data`，无 `SQLITE_PATH` 时 SQLite 落在 **`/data/one-api.db`**；compose 的 `./data:/data` 使其在宿主可见为 `./data/one-api.db`。这正是"同机发现"最应优先检查的路径。

### 2.3 支持的数据库（`common/database.go:7-12`）

```go
DatabaseTypeMySQL      DatabaseType = "mysql"
DatabaseTypeSQLite     DatabaseType = "sqlite"
DatabaseTypePostgreSQL DatabaseType = "postgres"
DatabaseTypeClickHouse DatabaseType = "clickhouse"
```

- 主库：SQLite / MySQL / PostgreSQL（ClickHouse 被显式拒绝：`model/main.go:144-148`）
- 日志库：`LOG_SQL_DSN` 可独立指向 MySQL/PG/**ClickHouse**（`model/main.go:140-155`）
- DSN 判别（`model/main.go:141-158`）：`clickhouse://|tcp://|http://|https://` → ClickHouse；`postgres://|postgresql://` → PG；以 `local` 开头 → SQLite；其余 → MySQL（自动补 `parseTime=true`）

### 2.4 其他关键环境变量（完整清单见 `.env.example`）

| 变量 | 默认 | 含义 / 检测用途 |
|---|---|---|
| `PORT` / `--port` | `3000` | 监听端口 |
| `HOST` | 空（全接口） | 绑定地址 |
| `SQL_DSN` | 空 → SQLite | 主库 DSN |
| `LOG_SQL_DSN` | 空 → 复用主库 | 日志库 DSN（可 ClickHouse） |
| `SQLITE_PATH` | `one-api.db` | SQLite 路径 |
| `SQL_MAX_IDLE_CONNS` / `SQL_MAX_OPEN_CONNS` / `SQL_MAX_LIFETIME` | `100` / `1000` / `60` | 连接池（`model/main.go:199-201`） |
| `REDIS_CONN_STRING` | 空 | 启用 Redis（共享缓存/多节点） |
| `SYNC_FREQUENCY` | `60` | 缓存/配置同步秒 |
| `MEMORY_CACHE_ENABLED` | false | 渠道/令牌内存缓存 |
| `BATCH_UPDATE_ENABLED` / `BATCH_UPDATE_INTERVAL` | false / `5` | 批量写（**影响日志延迟落库**） |
| `CHANNEL_UPDATE_FREQUENCY` | 空 | 渠道余额自动刷新 |
| `SESSION_SECRET` | 空（若设为 `random_string` 直接 `log.Fatal`） | 会话密钥；为空则用内置默认（`common/init.go:53-61`） |
| `CRYPTO_SECRET` | 落到 `SESSION_SECRET` | 加密密钥（`common/init.go:62-66`） |
| `SESSION_COOKIE_SECURE` / `SESSION_COOKIE_TRUSTED_URL` | false / 空 | Refresh Cookie Secure + OriginGuard |
| `PASSWORD_LOGIN_ENCRYPTION_ENABLED` | **false** | 登录密码 RSA-OAEP 加密（开启会阻断朴素登录脚本） |
| `ERROR_LOG_ENABLED` | false | **是否写 `logs` 表中 type=5 错误日志** |
| `STREAMING_TIMEOUT` | `300` | 流超时秒 |
| `RELAY_RESPONSE_HEADER_TIMEOUT` | `1800` | 等待上游响应头超时秒 |
| `TLS_INSECURE_SKIP_VERIFY` | false | 跳过上游 TLS 校验 |
| `TRUSTED_PROXIES` | 空（信任回环/RFC1918/fc00::/7 并告警） | Gin 可信代理 |
| `NODE_TYPE` | 空 → master | `slave` 表示从节点（不执行迁移） |
| `GENERATE_DEFAULT_TOKEN` | false | 用户注册自动建令牌 |
| `UPDATE_TASK` / `TASK_TIMEOUT_MINUTES` / `TASK_POLL_MAX_FAILURES` | true / `4320` / `20` | 异步任务 |
| `MAX_REQUEST_BODY_MB` | `128` | 请求体上限 |
| `CountToken`（注意大小写） | true | 是否本地计数 token |
| `VERSION` | 空 | 覆盖版本号 |
| `FRONTEND_BASE_URL` | 空 | 非空则前端重定向（master 节点忽略，`router/main.go:24-27`） |

### 2.5 默认管理员账号（极其重要）

```go
// model/main.go:createRootAccountIfNeed()
if err := DB.First(&user).Error; err != nil {
    common.SysLog(... "no user exists, create a root user for you: username is root, password is 123456")
    hashedPassword, _ := common.Password2Hash("123456")
    rootUser := User{ Username: "root", Password: hashedPassword,
        Role: common.RoleRootUser, Status: common.UserStatusEnabled,
        DisplayName: "Root User", Quota: 100000000 }
    DB.Create(&rootUser)
}
```

- **默认 `root` / `123456`**，初始额度 `100000000`（quota 单位，见 §6）
- 角色常量：`RoleGuestUser=0`、`RoleCommonUser=1`、`RoleAdminUser=10`、`RoleRootUser=100`（`common/constants.go:203-205`）
- 密码哈希：默认 bcrypt；可用 `ACCOUNT_PASSWORD_HASH_ALGORITHM=argon2id` 切换（`.env.example`）
- 系统初始化标记：`setups` 表（`model/setup.go:3-7`）+ 启动时 `model.CheckSetup()`（`main.go:360`）

---

## 3. 数据库表结构（逐列）

`AutoMigrate` 全量列表（`model/main.go:342-376`）：
`Channel, Token, User, UserSession, AuthFlow, ExternalIdentityClaim, PasskeyCredential, Option, LoginEncryptionKey, Redemption, Ability, Log, Midjourney, TopUp, QuotaData, Task, TaskPlugin, Model, Vendor, PrefillGroup, Setup, TwoFA, TwoFABackupCode, Checkin, SubscriptionOrder, UserSubscription, SubscriptionPreConsumeRecord, CustomOAuthProvider, UserOAuthBinding, PerfMetric, SystemInstance, SystemTask, SystemTaskLock, CasbinRule, AuthzRole, UserAccessToken`（+ 条件迁移 `SubscriptionPlan`，`model/main.go:397`；分类日志 `AuditLog`，`model/main.go:411`）。

### 3.1 `channels` — Channel（`model/channel.go:26-67`）

| Go 字段 | 列名 | 类型/标签 | 说明 |
|---|---|---|---|
| `Id` | `id` | int PK | |
| `Type` | `type` | int, default 0 | 渠道类型（见 `constant/channel_type.go`） |
| `Key` | `key` | not null | **上游密钥**（多 key 时存多行文本） |
| `OpenAIOrganization` | `openai_organization` | *string | |
| `TestModel` | `test_model` | *string | 渠道测试指定模型 |
| `Status` | `status` | int, default 1 | 1=启用 2=手动禁用 3=自动禁用 |
| `Name` | `name` | index | |
| `Weight` | `weight` | *uint, default 0 | 加权随机权重 |
| `CreatedTime` | `created_time` | bigint | |
| `TestTime` | `test_time` | bigint | 最近一次测试时间戳 |
| `ResponseTime` | `response_time` | int | **毫秒** |
| `BaseURL` | `base_url` | default '' | 上游地址覆盖 |
| `Other` | `other` | string | 历史遗留 |
| `Balance` | `balance` | float64 | **USD** |
| `BalanceUpdatedTime` | `balance_updated_time` | bigint | |
| `Models` | `models` | string | **逗号分隔模型清单** |
| `Group` | `group` | varchar(64) default 'default' | **逗号分隔分组** |
| `UsedQuota` | `used_quota` | bigint default 0 | 累计消耗 |
| `ModelMapping` | `model_mapping` | text | JSON `{"请求名":"上游名"}` |
| `StatusCodeMapping` | `status_code_mapping` | varchar(1024) | JSON 状态码映射 |
| `Priority` | `priority` | bigint default 0 | 优先级（越大越先） |
| `AutoBan` | `auto_ban` | int default 1 | 是否允许自动禁用 |
| `OtherInfo` | `other_info` | string | |
| `Tag` | `tag` | *string index | 标签（tag 模式） |
| `Setting` | `setting` | text | 渠道额外设置 JSON |
| `ParamOverride` | `param_override` | text | 请求参数覆盖 JSON |
| `HeaderOverride` | `header_override` | text | 请求头覆盖 JSON |
| `Remark` | `remark` | varchar(255) | |
| `ChannelInfo` | `channel_info` | **type:json** | 多 key 状态机（见下） |
| `OtherSettings` | `settings` | string | `dto.ChannelOtherSettings`（azure_version 等） |

`ChannelInfo`（`model/channel.go:68-76`）：`is_multi_key`、`multi_key_size`、`multi_key_status_list`(map[int]int)、`multi_key_disabled_reason`(map[int]string)、`multi_key_disabled_time`(map[int]int64)、`multi_key_polling_index`、`multi_key_mode`（`random`/`polling`，`constant/multi_key_mode.go:6-7`）。常量 `ChannelStatusReasonAllKeysDisabled = "All keys are disabled"`（`model/channel.go:64`）。

非持久化字段：`Keys []string gorm:"-"`（多 key 展开缓存）、`BalanceDetail`。

### 3.2 `abilities` — Ability（路由索引，`model/ability.go:18-26`）

```go
type Ability struct {
    Group     string  `gorm:"type:varchar(64);primaryKey;autoIncrement:false"`
    Model     string  `gorm:"type:varchar(255);primaryKey;autoIncrement:false"`
    ChannelId int     `gorm:"primaryKey;autoIncrement:false;index"`
    Enabled   bool
    Priority  *int64  `gorm:"bigint;default:0;index"`
    Weight    uint    `gorm:"default:0;index"`
    Tag       *string `gorm:"index"`
}
```

复合主键 `(group, model, channel_id)`。由 `(channel.Models × channel.Group)` 笛卡尔积生成（`model/ability.go:249-276`），`Enabled = (channel.Status == 1)`。

> **检测工具核心**：`abilities` 是最便宜的路由枚举表 —— `SELECT model, channel_id, enabled FROM abilities WHERE enabled = 1` 即可得到"哪些模型由哪些渠道服务"。

### 3.3 `users` — User（`model/user.go:79-115`）

关键列：`id`、`username`(unique)、`password`、`display_name`、`role`(int default 1)、`status`(int default 1；1 启用 2 禁用)、`email`、`github_id`/`discord_id`/`oidc_id`/`wechat_id`/`telegram_id`、`access_token`(char(32), unique，**已废弃**)、`access_token_created_at`、`quota`(int default 0)、`used_quota`、`request_count`、`group`(varchar(64) default 'default')、`aff_code`/`aff_count`/`aff_quota`/`aff_history`、`inviter_id`、`linux_do_id`、`setting`(text)、`remark`、`stripe_customer`、`created_at`、`last_login_at`、`auth_version`(bigint default 1)、`deleted_at`。

- 新版令牌体系：`access_token` 废弃 → **`user_access_tokens` 表**（`model/user_access_token.go:41-52`）：`id, user_id, name, token_hash(varchar64 uniqueIndex), token_hint(varchar8), scopes(varchar2048), expires_at, last_used_at, last_used_ip, created_at`
- `user_sessions`（登录会话）、`auth_flows`（2FA/安全验证流程）、`passkey_credentials`、`two_fas`/`two_fa_backup_codes`

### 3.4 `tokens` — Token（API Key，`model/token.go:14-37`）

| 列 | 类型/标签 | 说明 |
|---|---|---|
| `id` | int PK | |
| `user_id` | int index | |
| `key` | varchar(128) uniqueIndex | **48 位 `[0-9a-zA-Z]`，不含 `sk-` 前缀** |
| `status` | int default 1 | 1=启用 2=禁用 3=过期 4=额度耗尽 |
| `name` | index | |
| `created_time` / `accessed_time` | bigint | |
| `expired_time` | bigint default -1 | -1=永不过期 |
| `remain_quota` | int default 0 | |
| `unlimited_quota` | bool | |
| `model_limits_enabled` | bool | |
| `model_limits` | text | **逗号分隔白名单**（`GetModelLimits()`，`model/token.go:343-348`） |
| `allow_ips` | *string default '' | 换行分隔 CIDR 白名单（`GetIpLimits()`） |
| `used_quota` | int default 0 | |
| `group` | string default '' | 令牌绑定分组（空=用户分组） |
| `cross_group_retry` | bool | 仅 auto 分组有效 |
| `auto_groups` | text | JSON 数组 |
| `allow_user_quota_query` | bool | 是否允许用此令牌查自身额度 |
| `deleted_at` | | 软删 |

Key 生成：`common/utils.go:229-232` `GenerateKey()` → `GenerateRandomCharsKey(48)`；字符集 `keyChars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"`（`common/utils.go:204`，62 字符）。
线上传递：`Authorization: Bearer sk-<48位>`；服务端解析时 `TrimPrefix("sk-")` 再 `strings.Split(key, "-")[0]`（`middleware/auth.go:467-472`，`middleware/auth.go:563-575`）→ **`sk-` 之后的第一个 `-` 之前部分才是 key**。
`GetFullKey()` 直接返回 `token.Key`（`model/token.go:80-82`），即 API 返回的 key 不带 `sk-`，需调用方自行加前缀。

### 3.5 `logs` — Log（账单日志，`model/log.go:58-80`）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | int，索引 `idx_created_at_id(created_at,id)` / `idx_user_id_id(user_id,id)` | |
| `user_id` | int index | |
| `created_at` | int64 bigint index | **Unix 秒** |
| `type` | int index | 0=未知 1=充值 2=消费 3=管理 4=系统 5=错误 6=退款 7=登录（`model/log.go:83-92`） |
| `content` | string | 人类可读内容 |
| `username` | string index | |
| `token_name` | string index | |
| `model_name` | string index（复合 `index_username_model_name(model_name,username)`） | |
| **`quota`** | int default 0 | **本次结算额度（内部单位）** |
| `prompt_tokens` | int default 0 | |
| `completion_tokens` | int default 0 | |
| `use_time` | int default 0 | **秒** |
| `is_stream` | bool | |
| `channel` | int index | 实际列名 `channel`（映射 `ChannelId`） |
| `channel_name` | `gorm:"->"`（只读） | 查询时 join 填充 |
| `token_id` | int default 0 index | |
| `group` | string index | 计费用分组 |
| `ip` | string index | 仅在用户开启 `record_ip_log` 时写 |
| `request_id` | varchar(64) index `idx_logs_request_id` | |
| `upstream_request_id` | varchar(128) index `idx_logs_upstream_request_id` | |
| **`other`** | string（JSON 文本） | 计量细节（见下） |

**`other` 的存储形态**（`model/log_other.go:36-44,152-186`）：扁平 public 字段 + 三个受限子对象 `admin_info` / `root_info` / `audit_info`；对非 root 用户输出时会剥离这三个键与历史敏感键 `channel_id, channel_name, channel_type, reject_reason`（`model/log_other.go:19-26,232-260`）。

`other` 中已知 public 键（`service/log_info_generate.go:103-137`）：
`model_ratio`、`group_ratio`、`completion_ratio`、`cache_tokens`、`cache_ratio`、`model_price`、`user_group_ratio`、`frt`（首字延迟 ms）、`reasoning_effort`、`is_model_mapped`、`upstream_model_name`、`is_system_prompt_overwritten`、`image`、`image_ratio`、`image_output`、`audio_input_seperate_price`、`audio_input_token_count`、`audio_input_price`、`cache_creation_tokens`、`cache_creation_ratio`、`cache_creation_tokens_5m/1h/12h`、`cache_creation_ratio_5m/1h/12h`、`claude`、`usage_semantic`、`tool_surcharges`、`request_path`、`error_type`、`error_code`、`status_code`、`billing_mode`、`expr_b64`（tiered_expr）。

**结论：`logs` 表不存 prompt/completion 正文，只存 token 计数 + 计费参数。缓存 token 数记在 `other` 的 `cache_tokens` / `cache_creation_tokens*`，不在独立列。** 独立缓存 token 列只存在于看板聚合表 `quota_data`（`model/usedata.go:26-27` `cache_read_tokens`、`cache_creation_tokens`）。

### 3.6 `models` — Model（元数据，非计费；`model/model_meta.go:35-61`）

`id, model_name(varchar128, uniqueIndex uk_model_name_delete_at), description(text), icon, tags, vendor_id(index), endpoints(text), status(default 1), sync_official(default 1), created_time, updated_time, deleted_at, name_rule(int default 0)`；非持久化：`supported_endpoints`、`bound_channels`、`enable_groups`、`quota_types`、`matched_models`、`matched_count`、`has_metadata`、`configured_channel_count`、`square_state`。

**注意：本版本 `Model` 表已不含 `model_ratio` / `completion_ratio` / `cache_ratio` 列** —— 计费倍率走 `options` 表（见 §3.9 与 §6）。这是与 one-api 的重大差异。

### 3.7 `vendors` — Vendor（`model/vendor_meta.go:15-26`）

`id, name(varchar128 unique), description, icon, status, created_time, updated_time, deleted_at`。

### 3.8 其余表（简述）

| 表 | 结构摘要 | 证据 |
|---|---|---|
| `redemptions` | `id, user_id, key(char32 unique), status(default1), name(index), quota(default 100), created_time, redeemed_time, used_user_id, expired_time(0=不过期), deleted_at` | `model/redemption.go:13-26` |
| `prefill_groups`（分组预填） | `id, name(size64 unique), type(size32), items(json), description, created_time, updated_time, deleted_at` | `model/prefill_group.go:78-87` |
| `setups` | `id, version(varchar50), initialized_at(bigint)` | `model/setup.go:3-7` |
| `topups` | `id, user_id(index), amount(int64), money(float64), trade_no(unique), payment_method, payment_provider, create_time, complete_time, status` | `model/topup.go:15-26` |
| `quota_data`（看板） | `id, user_id, username, model_name, created_at, use_group, token_id, channel_id, node_name, token_used, count, quota, cache_read_tokens, cache_creation_tokens` | `model/usedata.go:13-28` |
| `tasks`（MJ/Suno/视频统一） | `id, created_at, updated_at, task_id(varchar191 index), platform(varchar30), user_id, group, channel_id, quota, action(varchar40), status(varchar20), fail_reason, submit_time, start_time, finish_time, progress, properties(json), private_data(json, 不下发), data(json)` | `model/task.go:52-74` |
| `midjourneys` | MJ 旧表（保留） | `model/midjourney.go` |
| `options` | 键值配置表（含**全部计费倍率 JSON**） | `model/option.go:156-166` |
| `subscriptions` 系列 | `subscription_plans` / `subscription_orders` / `user_subscriptions` / `subscription_pre_consume_records` | `model/subscription.go` |
| `system_tasks` / `system_task_locks` | 定时任务（渠道测试、余额刷新、上游模型同步、任务轮询）与 DB 租约 | `model/system_task.go` |
| `casbin_rule` / `authz_roles` | Casbin RBAC（细粒度管理员权限） | `model/casbin_rule.go`、`model/authz_role.go` |
| `checkins` | 签到 | `model/checkin.go` |
| `perf_metrics`, `system_instances`, `audit_logs` | 性能指标/节点心跳/审计 | `model/perf_metric.go` 等 |

### 3.9 `options` 表 —— 计费倍率的真实来源

写入点（`model/option.go:156-166`）：

```go
common.OptionMap["ModelRatio"]          = ratio_setting.ModelRatio2JSONString()
common.OptionMap["ModelPrice"]          = ratio_setting.ModelPrice2JSONString()
common.OptionMap["CacheRatio"]          = ratio_setting.CacheRatio2JSONString()
common.OptionMap["CreateCacheRatio"]    = ratio_setting.CreateCacheRatio2JSONString()
common.OptionMap["GroupRatio"]          = ratio_setting.GroupRatio2JSONString()
common.OptionMap["GroupGroupRatio"]     = ratio_setting.GroupGroupRatio2JSONString()
common.OptionMap["CompletionRatio"]     = ratio_setting.CompletionRatio2JSONString()
common.OptionMap["AudioCompletionRatio"]= ratio_setting.AudioCompletionRatio2JSONString()
```

读取/回写：`model/option.go:672-693`（`case "ModelRatio": ratio_setting.UpdateModelRatioByJSONString(value)` 等）。
另含 `QuotaPerUnit`（`model/option.go:170` 写、`model/option.go:702-703` 读，落到 `common.QuotaPerUnit`）。

> **检测工具要点**：`SELECT key, value FROM options WHERE key IN ('ModelRatio','ModelPrice','CacheRatio','CreateCacheRatio','CompletionRatio','GroupRatio','QuotaPerUnit')` 即可拿到**该实例的生效定价**（含管理员自定义覆盖），比读源码默认表更准确。

---

## 4. 管理 API 全量清单

### 4.1 统一响应封装

```go
// common/gin.go:334-340
func ApiSuccess(c *gin.Context, data any) {
    c.JSON(http.StatusOK, gin.H{"success": true, "message": "", "data": data})
}
// common/gin.go:294-298
func ApiErrorStatus(...) { body := gin.H{"success": false, "message": err.Error()} ... }
```

**所有 API 一律 HTTP 200**，靠 body 的 `success` 布尔判断成败（失败时 `message` 为错误文本，可能带 `code`/`fields`）。例外：鉴权中间件在 401/403 时用真实 HTTP 状态（`middleware/auth.go:62,66`）。

### 4.2 分页参数（`common/page_info.go:41-75`）

`?p=<页码，从1开始>`、`&page_size=<n>`；兼容别名 `ps`、`size`（令牌页）。返回 `data` 为 `PageInfo`：`{page, page_size, total, items}`（`common/page_info.go:9-15`）。
渠道列表额外返回 `type_counts`（按 type 分组计数，`controller/channel.go:296-315`）。

### 4.3 公开路由（`router/api-router.go:28-70`）

| Method | Path | 说明 |
|---|---|---|
| GET | `/api/setup` | 初始化状态（含 `database_type` 未初始化时） |
| POST | `/api/setup` | 首次初始化 |
| **GET** | **`/api/status`** | **无鉴权指纹接口** |
| GET | `/api/uptime/status` | Uptime Kuma 集成 |
| GET | `/api/models` | 需 `UserAuth` |
| GET | `/api/status/test` | 需 `AdminAuth` |
| GET | `/api/notice` `/api/user-agreement` `/api/privacy-policy` `/api/about` `/api/home_page_content` | 静态内容 |
| GET | `/api/pricing` | 价格页（HeaderNav 模块鉴权） |
| GET | `/api/rankings` `/api/perf-metrics*` | 排行/性能 |
| GET | `/api/ratio_config` | 倍率配置同步（**需 `ExposeRatioEnabled`，否则 403**，`controller/ratio_config.go:13-23`） |
| GET | `/api/user/groups` | 用户可用分组（公开） |
| POST | `/api/user/login` | **登录** |
| POST | `/api/user/register` | 注册 |
| GET | `/api/user/login/encryption-key` | 登录加密公钥 |
| POST | `/api/user/login/2fa` `/api/user/login/verify` | 2FA / 登录验证 |
| POST | `/api/user/auth/refresh` `/api/user/auth/logout` | 刷新/登出（OriginGuard） |
| POST | `/api/oauth/state`、`GET /api/oauth/:provider` | OAuth |
| POST | `/api/stripe/webhook` `/api/creem/webhook` `/api/waffo/webhook` `/api/waffo-pancake/webhook/:env` | 支付回调 |
| GET | `/api/verify/methods`、`POST /api/verify` | **安全验证（step-up）** |

### 4.4 `/api/user/*`（用户自助，`middleware.UserAuth`；`router/api-router.go:135-186`）

`GET /api/user/sessions`、`DELETE /api/user/sessions/:sid`、`POST /api/user/sessions/revoke-others`、`GET /api/user/self`、`GET /api/user/self/groups`、`PUT /api/user/self`、`DELETE /api/user/self`、`GET /api/user/models`、`GET /api/user/aff`、`GET /api/user/topup/info`、`GET /api/user/topup/self`、`POST /api/user/topup`、`POST /api/user/pay`、`POST /api/user/amount`、`/api/user/stripe|creem|waffo|waffo-pancake/*`、`POST /api/user/aff_transfer`、`PUT /api/user/setting`、`GET/POST /api/user/checkin`、`/api/user/2fa/*`、`/api/user/passkey/*`、`/api/user/oauth/bindings`。
**访问令牌管理**：`GET|POST /api/user/access_tokens`、`GET /api/user/access_tokens/catalog`、`GET /api/user/access_tokens/scopes`、`PATCH|DELETE /api/user/access_tokens/:id`、`DELETE /api/user/access_tokens/legacy`。

### 4.5 `/api/user/*` 管理面（`middleware.AdminAuth`；`router/api-router.go:188-206`）

`GET /api/user/`（列表）、`GET /api/user/search`、`GET /api/user/:id`、`POST /api/user/`（建用户）、`POST /api/user/manage`（禁用/改额/改分组）、`PUT /api/user/`、`DELETE /api/user/:id`、`GET /api/user/topup`、`POST /api/user/topup/complete`、`GET /api/user/2fa/stats`、`DELETE /api/user/:id/2fa`、`DELETE /api/user/:id/reset_passkey`。

### 4.6 `/api/channel/*`（`router/channel-router.go:40-107`）

`AdminAuth` 为组级中间件；下列每条还有 Casbin 权限（`authz.ChannelRead/ChannelWrite/ChannelOperate/ChannelSensitiveWrite`）：

| Method | Path | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/channel/priority/order` | Read | 优先级顺序 |
| POST | `/api/channel/priority/reorder` | Write | 重排优先级 |
| **GET** | **`/api/channel/`** | Read | **渠道列表（分页）** |
| GET | `/api/channel/search` | Read | 搜索 |
| GET | `/api/channel/models` | Read | 渠道模型并集 |
| GET | `/api/channel/models_enabled` | Read | 已启用模型 |
| GET | `/api/channel/default_base_urls` | Read | 各类型默认 base |
| GET | `/api/channel/ops` | Read | 运维指标 |
| **GET** | **`/api/channel/:id`** | Read | **单渠道详情（不含 key）** |
| **GET** | **`/api/channel/test`** | Operate | **测试全部渠道** |
| **GET** | **`/api/channel/test/:id`** | Operate | **测试单渠道**（可选 `?model=&endpoint_type=&stream=`） |
| **GET** | **`/api/channel/update_balance`** | Operate | 全量刷新余额 |
| **GET** | **`/api/channel/update_balance/:id`** | Operate | 刷新单渠道余额 |
| GET | `/api/channel/update_balance/task/:task_id` | Operate | 余额任务进度 |
| POST | `/api/channel/` | **SensitiveWrite** | 新建渠道 |
| PUT | `/api/channel/` | Write | 更新渠道 |
| POST | `/api/channel/status/batch` | Operate | 批量改状态 |
| POST | `/api/channel/:id/status` | Operate | 单渠道改状态 |
| DELETE | `/api/channel/disabled` | SensitiveWrite | 删所有禁用渠道 |
| POST | `/api/channel/tag/disabled` `/tag/enabled`、`PUT /api/channel/tag`、`POST /api/channel/batch/tag` | | 标签操作 |
| DELETE | `/api/channel/:id` | SensitiveWrite | 删除 |
| POST | `/api/channel/batch` | SensitiveWrite | 批量删除 |
| POST | `/api/channel/fix` | Operate | 修复 ability 表 |
| **GET** | **`/api/channel/fetch_models/:id`** | Operate | **拉取上游模型清单** |
| POST | `/api/channel/fetch_models` | SensitiveWrite | 批量拉取 |
| GET | `/api/channel/:id/vllm/status` `/sglang/status` | Read | 推理框架状态 |
| GET | `/api/channel/:id/codex/usage`（+`/reset-credits`）、`POST /api/channel/:id/codex/usage/reset` | Read/Operate | Codex 配额 |
| POST | `/api/channel/:id/codex/refresh` | SensitiveWrite | 刷新 Codex 凭证 |
| POST | `/api/channel/:id/plugin_login`（+`/continue`、`/plugin_login/callback`） | SensitiveWrite | 插件登录 |
| GET | `/api/channel/:id/plugin_credentials` | Read | 插件凭证摘要 |
| POST | `/api/channel/ollama/pull` `/pull/stream`、`DELETE /ollama/delete`、`GET /ollama/version/:id` | SensitiveWrite | Ollama |
| GET | `/api/channel/tag/models` | Read | 标签模型 |
| POST | `/api/channel/copy/:id` | SensitiveWrite | 复制渠道 |
| POST | `/api/channel/multi_key/manage` | Operate | 多 key 管理 |
| POST | `/api/channel/upstream_updates/{detect,detect_all,apply,apply_all}` | Operate/Write | 上游模型变更 |
| **POST** | **`/api/channel/:id/key`** | **RootAuth + CriticalRateLimit + SecureVerificationRequired** | **读取渠道明文密钥** |

**渠道列表请求参数**（`controller/channel.go:223-240`）：`p`、`page_size`、`id_sort`、`sort_by`（`id|name|priority|balance|response_time|test_time`，`model/channel.go:94-102`）、`sort_order`（`asc` 其他=desc）、`tag_mode`、`group`（支持逗号分隔匹配）、`status`（`-1`/缺省=全部；`1` 或 `enabled`=启用；`0` 或 `disabled`=禁用含自动+手动；其他值=全部，`controller/channel.go:62-71` `parseStatusFilter`）、`type`（渠道类型编号）。
**响应 `data`**：`{items: [Channel...], total, page, page_size, type_counts:{<type>:<count>}}`（`controller/channel.go:309-315`）。列表**显式 `Omit("key")`**（`controller/channel.go:282`），单查询也 `GetChannelById(id, false)` → `DB.Omit("key")`（`model/channel.go:491-503`）。

### 4.7 `/api/token/*`（`middleware.UserAuth`；`router/api-router.go:288-305`）

`GET /api/token/`（列表）、`GET /api/token/search`、`GET /api/token/auto-groups`、`GET /api/token/:id`、**`POST /api/token/:id/key`**（读明文 key，CriticalRateLimit + DisableCache，不要求 SecureVerification）、`POST /api/token/`（新建）、`PUT /api/token/`、`DELETE /api/token/:id`、`POST /api/token/batch`、`POST /api/token/batch/keys`（批量读 key）。

新建请求体（`controller/token.go:35-45` + `299-366`）：

```json
{ "name":"...", "expired_time":-1, "remain_quota":0, "unlimited_quota":false,
  "model_limits_enabled":false, "model_limits":"", "allow_ips":"",
  "group":"", "cross_group_retry":false,
  "auto_groups":{"groups":[...]}, "allow_user_quota_query":true }
```

（字段直接内嵌 `model.Token`，故上述列名即 JSON 键。）

### 4.8 日志 API（`router/api-router.go:314-330`）

| Method | Path | 鉴权 | 参数 | 返回 |
|---|---|---|---|---|
| GET | `/api/log/` | Admin | `p,page_size,type,start_timestamp,end_timestamp,model_name,token_name,group,request_id,upstream_request_id,username,channel` | `PageInfo{items:[Log]}` |
| GET | `/api/log/stat` | Admin | 同上（无分页） | `{quota, rpm, tpm}` |
| GET | `/api/log/search` | Admin | 同上 | 分页 |
| GET | `/api/log/self` | User | 无 `username`/`channel` | 分页 |
| GET | `/api/log/self/stat` `/self/search` | User | | |
| GET | `/api/log/export` | Admin | | **NDJSON 流**，逐行 JSON log，末尾附 API 结果对象（`controller/log.go:111-152`） |
| GET | `/api/log/self/export` | User | | 同上 |
| GET | `/api/log/token` | `TokenAuthReadOnly`（用 `sk-` 令牌查自身日志） | | |

`type` 取值见 §3.5（2=消费，5=错误）。日志排序 `created_at desc, id desc`（`model/log.go:539`）。**日志时间范围受 `log_max_range_days` 限制**（`controller/log.go:39-55`）。

### 4.9 其他管理端点

| Method | Path | 鉴权 | 用途 |
|---|---|---|---|
| GET | `/api/group/` | Admin | 分组名列表（`controller/group.go:14-24`，返回 `[string]`） |
| GET/POST/PUT/DELETE | `/api/redemption/`（+`/search`、`/:id`、`/batch`、`/invalid`） | Admin | 兑换码 |
| GET | `/api/audit` / `/api/audit/self` | Admin / User | 审计日志 |
| GET/PUT | `/api/option/` | **Root** | 全部配置（含倍率） |
| GET/PATCH | `/api/option/model_pricing`（+`/issues`、`/preview`、`/convert`） | Root | 模型定价配置 |
| POST | `/api/option/rest_model_ratio` | Root | 重置倍率 |
| GET/POST/PUT/DELETE | `/api/models/`（+`/search`、`/:id`、`/missing`、`/square_usage`、`/sync_upstream`、`/sync_upstream/preview`） | Admin | 模型元数据 |
| GET/POST/PUT/DELETE | `/api/vendors/`（+`/search`、`/:id`、`/operations`） | Admin | 供应商元数据 |
| GET/POST/PUT/DELETE | `/api/prefill_group/` | Admin | 分组预填 |
| GET | `/api/data/` `/api/data/users` `/api/data/flow`（self 变体） | Admin/User | 看板数据 |
| GET/DELETE | `/api/system-task/*`、`/api/system-info/*` | Root | 定时任务/节点 |
| GET | `/api/mj/` `/api/task` | Admin | MJ/任务 |
| GET | `/api/usage/token/` | `TokenAuthReadOnly` | 令牌用量 |
| GET | `/api/ratio_sync/channels`、`POST /api/ratio_sync/fetch` | Root | 从上游同步倍率 |
| `/api/plugin/task/*`、`/api/request_plugin/*` | Root | 插件管理 |
| `/api/deployments/*` | Admin | 模型部署（IoNet） |

### 4.10 数据面路由（`router/relay-router.go`）

`/v1/models`（GET，`TokenAuth`，按请求头分流 OpenAI/Anthropic/Gemini 输出格式，`router/relay-router.go:25-34`）、`/v1/models/:model`、`/v1beta/models`、`/v1beta/openai/models`、`/pg/chat/completions`（Playground，UserAuth）、`/v1/responses`（GET，WebSocket）、`/v1/realtime`（WS）、`/v1/messages`（Claude）、`/v1/completions`、`/v1/chat/completions`、`/v1/responses/compact`、`/v1/alpha/search`、`/v1/tools/search|fetch`、`/v1/edits`、`/v1/embeddings`、`/v1/audio/{transcriptions,translations,speech}`、`/v1/rerank`、`/v1/engines/:model/embeddings`、`/v1/models/*path`（Gemini）、`/v1/moderations`、`/v1beta/models/*path`、`/mj/*` 与 `/:mode/mj/*`（MJ 代理）。

---

## 5. 数据面与渠道选择 / 错误处理

### 5.1 请求链路

`router.SetRelayRouter` → 全局中间件 `CORS` `DecompressRequestMiddleware` `BodyStorageCleanup` `StatsMiddleware`（`router/relay-router.go:16-19`）→ 组级 `RouteTag("relay")` `SystemPerformanceCheck()` `TokenAuth()`（`/v1`）或 `TokenAuth()+Distribute()`（`/mj`）→ `ModelRequestRateLimit()` → `Distribute()` → `controller.Relay(c, format)`（`relay-router.go:71-222`）。

`middleware.TokenAuth()`（`middleware/auth.go:534-655`）：
1. WebSocket 子协议 `openai-insecure-api-key.<key>` → 注入 `Authorization`（`middleware/auth.go:628-631`）
2. `/v1/messages`、`/v1/models*` 优先取 `x-api-key`；`/v1/models`、`/v1beta/models*` 可 `?key=`（`middleware/auth.go:538-553`）
3. `Bearer ` 去前缀 → `TrimPrefix("sk-")` → `Split("-")[0]` 取真 key
4. `model.ValidateUserToken(key)`（含 Redis/内存缓存）
5. IP 白名单校验（`common.IsIpInCIDRList`）
6. 用户状态校验、用户/令牌分组校验（`GetUserUsableGroups` + `ratio_setting.ContainsGroupRatio`）
7. `SetupContextForToken` 注入 `token_id/token_name/token_unlimited_quota/token_quota/token_model_limit_enabled/token_model_limit/token_group/token_cross_group_retry`，并把 `ContextKeyUsingGroup` 设为生效分组

**管理员可用 `sk-<key>-<channelId>` 指定渠道**（`parts[1]`，`middleware/auth.go:705-720`），这对检测工具很有用：可定向打击单一渠道。

### 5.2 渠道选择算法（`model/ability.go:120-188`）

```
1) SELECT abilities WHERE group=? AND model=? AND enabled=1 ORDER BY priority DESC, weight DESC
   （mem 缓存路径同理，见 model/channel_cache.go）
2) 若为空且 RoutingMatchModelName(model) 不同 → 用归一化名重试（去掉 @ 修饰等）
3) 按 priority 去重降序 → 取 priorities[retry]（retry 超出则取最小 priority）
4) 在该 priority 桶内加权随机：weightSum = Σ(ability.Weight + 10)；weight = rand(weightSum)；
   依次 weight -= (ability.Weight+10)，首次 weight<=0 者胜出（即 weight+10 的加权）
5) DB.First(&channel, "id = ?", 选中 ChannelId)
```

即：**先按 priority 分层，同层按 `weight+10` 加权随机**。失败重试时 `retry` 递增 → 逐层降级（`getPriority`，`model/ability.go:75-103`）。

`middleware/distributor.go` 会附加约束过滤（`ChannelSatisfiesFilters`）：请求路径、任务插件身份、渠道固定（affinity）等（`middleware/distributor.go:42-48`、`model/ability.go:190-236`）。

### 5.3 模型映射（数据面）

`middleware/distributor.go:715` 把渠道的 `model_mapping` 塞入 context（`constant.ContextKeyChannelModelMapping`），随后 `relay/helper/model_mapped.go:14-69`：
- 解析 JSON map，**支持链式 A→B→C**，带环检测（`model_mapping_contains_cycle`）
- 命中后 `info.UpstreamModelName = currentModel`、`info.IsModelMapped = true`，并 `request.SetModelName(info.UpstreamModelName)`
- 未命中则 `UpstreamModelName` 保持请求名

**计费使用 origin/billing 名而非 upstream 名**（见 §6.2），即映射不改变价格。

### 5.4 错误处理 / 自动禁用 / 重试

`service/relay_error.go`：
- `DecideRelayRetry`（`service/relay_error.go:20-54`）：渠道类错误 → retry；`SkipRetry` 标记 → stop；`retryTimes<=0` → stop；状态码在 `ShouldRetryByStatusCode` → retry；`IsAlwaysSkipRetryCode/StatusCode` → stop
- `ProcessChannelError`（`service/relay_error.go:62-78`）：记录错误日志 → `ShouldDisableChannel(err) && channelError.AutoBan` → `gopool.Go(DisableChannel(...))`（异步）→ `RecordRelayErrorLog`

`service/channel.go:65-92`：
```go
func ShouldDisableChannel(err *types.NewAPIError) bool {
    if !common.AutomaticDisableChannelEnabled { return false }
    switch RelayErrorSource(err) {
    case "channel": return true     // 渠道密钥/配置类，必禁用
    case "local":   return false    // new-api 自身产生的错误从不禁用
    }
    if types.IsSkipRetryError(err) { return false }
    if operation_setting.ShouldDisableByStatusCode(err.StatusCode) { return true }
    return AcSearch(strings.ToLower(err.Error()), operation_setting.AutomaticDisableKeywords, true)
}
```
`DisableChannel`（`service/channel.go:30-53`）：`UpdateChannelStatus(id, usingKey, ChannelStatusAutoDisabled=3, reason)`；成功则关闭该渠道活动 WebSocket 并通知关注者。多 key 时按 key 粒度禁用（`usingKey`）。

**状态码语义**：1=启用、2=手动禁用、3=自动禁用（`common/constants.go:271-274`）；`ShouldEnableChannel`（`service/channel.go:94-105`）仅在"无错 + 当前为自动禁用 + 允许自动启用"时恢复。

错误日志（`service/relay_error.go:83-110`）：受 `constant.ErrorLogEnabled`（env `ERROR_LOG_ENABLED`，默认 **false**）与 `types.IsRecordErrorLog(err)` 双重门控，写入 `logs` 表 `type=5`（`LogTypeError`），`other` 含 `request_path`、`error_type`、`error_code`、`status_code`，`content` 为脱敏后的上游错误。

### 5.5 用量统计与结算入口

`service/text_quota.go:PostTextConsumeQuota`（`service/text_quota.go:391-...`）：
1. `summary := calculateTextQuotaSummary(...)` → 算出 `summary.Quota`
2. 若 `!hasBillableUsage()` → 不扣费，仅记日志提示（"Upstream returned no usage, so nothing was charged"）
3. 否则 `model.UpdateUserUsedQuotaAndRequestCount(userId, quota)`、`model.UpdateChannelUsedQuota(channelId, quota)`
4. `SettleBilling(ctx, relayInfo, summary.Quota)`（钱包/订阅）→ 未走订阅时 `DecreaseUserQuota/IncreaseUserQuota`（`service/quota.go:440-487`）
5. 写消费日志（`model.RecordConsumeLog`，`model/log.go:340-...`），`content` 由 `LogOther.setContent` 生成，`other` 由 `GenerateTextOtherInfo`/`GenerateClaudeOtherInfo` 生成

预扣：`PreConsumeTokenQuota`（`service/quota.go:408-427`）→ `model.TryReserveTokenQuota(tokenId, tokenKey, quota, unlimited)` **原子检查+预扣**，不足则报 `token quota is not enough, token remain quota: X, need quota: Y`。

---

## 6. 计费算法（逐公式 + 代码位置 + 默认倍率表）

### 6.1 单位定义（`common/constants.go:22`）

```go
var QuotaPerUnit = 500 * 1000.0 // $0.002 / 1K tokens   → 500000
```

即 **500000 quota = $1**；1 quota = $0.000002。日志里 `quota` 一律是该内部单位。`.env`/`options` 可将 `QuotaPerUnit` 改成其他值。

one-api 血统常量（`setting/ratio_setting/model_ratio.go:13-17`）：

```go
const (
    USD2RMB = 7.3 // 暂定 1 USD = 7.3 RMB
    USD     = 500 // $0.002 = 1 -> $1 = 500
    RMB     = USD / USD2RMB
)
```

`model_ratio = USD/1K tokens 价格 × 500`（例：`gpt-4o = 1.25` 注释 `$2.5 / 1M tokens`；`gpt-4.1 = 1.0` 注释 `$2 / 1M tokens`）。

### 6.2 单请求额度公式（`service/text_quota.go:260-390`，核心）

设（全部用 `shopspring/decimal` 精确算）：
- `P` = prompt 剩余基础 token 数（**已扣减缓存/图片/音频部分**）
- `Cr` = 缓存读取 token（`usage.PromptTokensDetails.CachedTokens`，Claude 语义下为 `cache_read_input_tokens`）
- `Cw` = 缓存写入 token（`CacheCreationTokensTotal()`；Claude 拆分 `5m`/`1h`，OpenAI 系另有 `12h`）
- `I` = 图片 token、`A` = 音频 token
- `C` = completion token
- `R_model` = ModelRatio、`R_group` = GroupRatio、`R_completion` = CompletionRatio
- `R_cache` = CacheRatio、`R_cache_create` = CreateCacheRatio（+`_5m`/`_1h`/`_12h`）、`R_image` = ImageRatio
- `QPU` = QuotaPerUnit

```go
// service/text_quota.go:310-365（按量计费，PriceData.UsePrice == false）
ratio := dModelRatio.Mul(dGroupRatio)                     // R_model * R_group
baseTokens := dPromptTokens
if dCacheTokens != 0 {
    if !IsClaudeUsageSemantic && !legacyClaudeDerived {
        baseTokens = baseTokens.Sub(dCacheTokens)         // OpenAI 语义：prompt 含 cache，需扣除
    }
    cachedTokensWithRatio = dCacheTokens.Mul(dCacheRatio)
}
if dCachedCreationTokens != 0 || hasSplitCacheCreationTokens {
    if !IsClaudeUsageSemantic && !legacyClaudeDerived {
        baseTokens = baseTokens.Sub(dCachedCreationTokens)
        cachedCreationTokensWithRatio =
            (Cw - Cw12h) * R_cache_create + Cw12h * R_cache_creation_12h
    } else {
        remaining := max(Cw - Cw5m - Cw1h, 0)
        cachedCreationTokensWithRatio =
            remaining * R_cache_create + Cw5m * R_5m + Cw1h * R_1h
    }
}
if dImageTokens != 0 { baseTokens -= I; imageTokensWithRatio = I * R_image }
if dAudioTokens != 0 { /* 单独按 $/1M 单价算 audioInputQuota */ }
if baseTokens.IsNegative() { baseTokens = decimal.Zero }   // OpenAI cache 计数可重叠，钳零

promptQuota     := baseTokens + cachedTokensWithRatio + imageTokensWithRatio + cachedCreationTokensWithRatio
completionQuota := dCompletionTokens.Mul(dCompletionRatio)  // C * R_completion
quotaDecimal    := (promptQuota + completionQuota) * ratio  // ×(R_model*R_group)
quotaDecimal     = quotaDecimal + audioInputQuota
quotaDecimal     = relayInfo.PriceData.ApplyOtherRatiosToDecimal(quotaDecimal)  // 图片 n 等乘子
quotaDecimal     = quotaDecimal + ToolCallSurchargeQuota        // 工具调用附加费
if !ratio.IsZero() && quotaDecimal <= 0 { quotaDecimal = 1 }    // 非免费模型最小计费 1
quota = QuotaFromDecimalChecked(quotaDecimal)
```

按次计费（`PriceData.UsePrice == true`，即配置了 `ModelPrice`）：

```go
// service/text_quota.go:372-379
quotaDecimal := dModelPrice * QPU * dGroupRatio
             + audioInputQuota
             + otherRatios
             + ToolCallSurchargeQuota
```

若 `!hasBillableUsage()` → `quota = 0`（`service/text_quota.go:381-386`）。

**等价简式（无缓存/图片/音频时）**：

```
quota = (prompt_tokens + completion_tokens × CompletionRatio) × ModelRatio × GroupRatio
```

### 6.3 预扣公式（`relay/helper/price.go:93-129`）

```go
preConsumeMultiplier := operation_setting.InputPreConsumeMultiplier()
preConsumedTokens := float64(promptTokens) * preConsumeMultiplier
ratio := modelRatio * groupRatio
preConsumedQuota := QuotaFromFloatStrict(preConsumedTokens * ratio)
```
按次计费时：`QuotaToPreConsume = round(ModelPrice × QuotaPerUnit × GroupRatio)`（`relay/helper/price.go:196-203`）。
按量但按次接口（MJ/Task，`ModelPriceHelperPerCall`）：`quota = ModelPrice × QPU × GroupRatio`；无 price 时取 `ModelRatio/2 × QPU × GroupRatio`（`relay/helper/price.go:255-257`）。
结算时差额修正：`PostConsumeQuota` 用实际 `quota`（正数补扣、负数退还），见 §5.5。

### 6.4 计费模型名的解析（`relay/helper/price.go:309-342`）

`resolveBillingModelName(origin)` 依次尝试：原文（无 `@` 修饰时）→ `CanonicalBillingModelNames` → DeepSeek thinking 尾巴的基础名 → `BaseModelName`；**第一个在定价表里命中的名字胜出**，全不中则回落 `base`。结果写入 `info.BillingModelName`，用于取倍率。**即：`model_mapping` 的上游名不影响定价。**

### 6.5 默认倍率表（节选，`setting/ratio_setting/*.go`）

**ModelRatio 默认值**（`setting/ratio_setting/model_ratio.go:28+` `defaultModelRatio`）：

| 模型 | ModelRatio | 备注（源码注释） |
|---|---|---|
| `gpt-4` | 15 | |
| `gpt-4o` | 1.25 | `$2.5 / 1M tokens` |
| `gpt-4.1` | 1.0 | `$2 / 1M tokens` |
| `gpt-4.1-mini` | 0.2 | `$0.4 / 1M tokens` |
| `gpt-5` | 0.625 | |
| `o3-mini` | 0.55 | |
| `claude-sonnet-4-5-20250929` | 1.5 | |
| `gemini-2.5-pro` | 0.625 | |
| `deepseek-chat` | `0.27 / 2` = 0.135 | |
| 未配置的模型 | **37.5**（`GetModelRatio` 兜底，`model_ratio.go:388-391`） | 仅当 `SelfUseModeEnabled` 时视为成功 |

**CompletionRatio**（`setting/ratio_setting/model_ratio.go:483-606` `getHardcodedCompletionModelRatio`，硬编码并区分 Locked）：

| 匹配规则 | Ratio | Locked |
|---|---|---|
| 后缀 `-all` / `-gizmo-*` | 2 | false |
| `gpt-4o-2024-05-13` | 3 | **true** |
| 其他 `gpt-4o*` | 4 | false |
| `gpt-4o-mini-tts*` | 20 | false |
| `gpt-5*`（无 `.`） | **8** | **true** |
| `gpt-5.4*` | 6（`nano` 6.25） | true |
| `gpt-5.5+` | 6 | false |
| `gpt-4.5-preview*` | 2 | true |
| `gpt-4-turbo*` / `*gpt-4-1106*` / `*gpt-4-1105*` | 3 | true |
| 其他 `gpt-4*` | 2 | false |
| `o1*` / `o3*` | 4 | true |
| `chatgpt-4o-latest` | 3 | true |
| `claude-3*` / `claude-sonnet-4*` / `claude-opus-4*` / `claude-haiku-4*` | 5 | true |
| `gpt-3.5-turbo` 或 `*0125` | 3 | true |
| `*1106` | 2 | true |
| 其他 `gpt-3.5*` | 4/3 | true |
| `mistral-*` | 3 | true |
| `gemini-1.5*` / `gemini-2.0*` | 4 | true |
| `gemini-2.5-pro` | 8 | false |
| `gemini-2.5-flash-preview*` | 3.5/0.15 | false |
| `gemini-2.5-flash*`（非 lite） | 2.5/0.3 | false |
| `gemini-3-pro-image*` | 60 | false |
| `gemini-3-pro*` | 6 | false |
| `command-r` / `command-r-plus(-08-2024)` / `command-r-08-2024` | 3 / 5 / 4 | true |
| **兜底** | **1** | false |

用户/管理员可在 `options.CompletionRatio` 覆盖（除 Locked 项与含 `/` 的名字，`ResolveCompletionRatio`，`model_ratio.go:456-481`）。

**CacheRatio / CreateCacheRatio**（`setting/ratio_setting/cache_ratio.go`）：

```go
const (
    DefaultCacheRatio       = 1.0
    DefaultCreateCacheRatio = 1.25
)
```
- `defaultCacheRatio` 显式表：`gpt-4*`/`gpt-4o*`/`o1*`/`o3-mini` = **0.5**；`gpt-4.1*` = **0.25**；`gpt-5*` = **0.1**；`deepseek-*` = **0.25**；`claude-3*` / `claude-*-4-*` = **0.1**；`gemini-3-*` = 0.1（`cache_ratio.go:12-86`）
- `defaultCreateCacheRatio` = **1.25**（`cache_ratio.go:88-131`，主要是 claude 系与 gpt-5.6-*）
- 查询：`GetCacheRatio(name)` 未命中返回 `DefaultCacheRatio`（1.0）；`GetCreateCacheRatio` 未命中返回 1.25（`cache_ratio.go:163-178`）
- Claude 1h 写入：`cacheCreationRatio1h = cacheCreationRatio × ClaudeCacheCreation1hMultiplier`（`relay/helper/price.go:114-117`）
- OpenAI 12h 写入：`cacheCreationRatio12h = cacheCreationRatio × OpenAICacheCreation12hMultiplier`（`relay/helper/price.go:117`）

**GroupRatio**（`setting/ratio_setting/group_ratio.go:12-24`）：`default: 1`、`vip: 1`、`svip: 1`；`GroupGroupRatio` 示例 `vip → edit_this: 0.9`（用户组 × 使用组的特殊倍率，`relay/helper/price.go:51-60`）。

**ModelPrice（按次）**（`setting/ratio_setting/model_ratio.go:272+`）：`suno_music 0.1`、`suno_lyrics 0.01`、`dall-e-3 0.04`、`imagen-3.0-generate-002 0.03`、`black-forest-labs/flux-1.1-pro 0.04`、`gpt-4-gizmo-* 0.1`、`mj_* 0.05~0.8`、`sora-2 0.3` 等。

### 6.6 "预期 vs 实际"重建配方（给检测工具）

```
expected_quota =
    ( prompt_tokens_net + cached_tokens × CacheRatio
      + cache_write_tokens × CreateCacheRatio
      + image_tokens × ImageRatio )
  × ModelRatio × GroupRatio
  + completion_tokens × CompletionRatio × ModelRatio × GroupRatio
  + tool_surcharges + audio_input
```
其中 `prompt_tokens_net`：
- OpenAI 语义：`prompt_tokens - cached_tokens - cache_write_tokens - image_tokens (- audio_tokens)`
- Claude 语义：`prompt_tokens` 自身已不含 cache（`isOpenRouterClaudeBilling` 分支另做扣减，`service/text_quota.go:277-286`）

校验通路：`logs.quota`（实际扣费）对 `logs.other.model_ratio / group_ratio / completion_ratio / cache_ratio / cache_creation_ratio / model_price / user_group_ratio`（可从日志自证），或对 `options` 表中的生效倍率。

**注意**：`logs.quota` 可能因 `QuotaClamp` 饱和（`common/quota_math.go:13-17` `MaxQuota = math.MaxInt32`）或最小计费 1 而与公式有 ±1 差异；`other.admin_info.quota_saturation` 会记录饱和事件（`service/text_quota.go:368-369` `noteQuotaClamp`）。

---

## 7. 内置渠道测试机制

### 7.1 触发入口

- 单个：`GET /api/channel/test/:id`（可选 `?model=&endpoint_type=&stream=`）（`controller/channel-test.go:890-953`）
- 全量：`GET /api/channel/test`
- 定时：注册为系统任务（`main.go:191` `controller.RegisterScheduledSystemTasks()`；健康检查实现 `testChannelForHealthCheck`，`controller/channel-test.go:965-...`），支持"被动恢复"模式（`controller/channel-test.go:1173`）

### 7.2 实际发送的请求（`controller/channel-test.go:103-200, 746-885`）

测试**不直连上游**，而是构造 `gin` 测试上下文走完整 relay 管线（`httptest.NewRequest` + `gin.CreateTestContext`，`controller/channel-test.go:127-128,196`）。

模型选择（`controller/channel-test.go:131-143`）：
1. `?model=` 指定
2. `channel.TestModel`
3. `channel.GetModels()[0]`
4. 兜底 **`gpt-4o-mini`**

路径选择（`controller/channel-test.go:145-190`）：默认 `/v1/chat/completions`；自动探测：
- 含 `rerank` → `/v1/rerank`
- 含 `embedding`/`m3e`/`bge-`/`embed` 或渠道为 MokaAI → `/v1/embeddings`
- VolcEngine + `seedream` → `/v1/images/generations`
- 含 `codex` → `/v1/responses`

请求体（`controller/channel-test.go:746-885` `buildTestRequest`）：

```go
// 通用 chat（controller/channel-test.go:868-884）
testRequest := &dto.GeneralOpenAIRequest{
    Model: model, Stream: lo.ToPtr(isStream),
    Messages: []dto.Message{{Role: "user", Content: "hi"}},
}
if isStream { testRequest.StreamOptions = &dto.StreamOptions{IncludeUsage: true} }
if dto.IsOpenAIReasoningOModel(model) { testRequest.MaxCompletionTokens = lo.ToPtr(uint(16)) }
else if strings.Contains(model, "thinking") { if !strings.Contains(model,"claude") { MaxTokens = 50 } }
else if strings.Contains(model, "gemini") { MaxTokens = 3000 }
else { MaxTokens = 16 }
```

→ 即经典的 **`{"model": <test_model>, "messages":[{"role":"user","content":"hi"}], "max_tokens":16}`**。
各端点变体（`controller/channel-test.go:750-835`）：
- Embeddings：`{"model":m,"input":["hello world"]}`
- Image：`{"model":m,"prompt":"a cute cat","n":1,"size":"1024x1024"}`
- Rerank：`{"model":m,"query":"What is Deep Learning?","documents":[...2 条],"top_n":2}`
- OpenAI Responses：`{"model":m,"input":[{"role":"user","content":"hi"}],"stream":<isStream>}`
- Claude：`{"model":m,"stream":<isStream>,"max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`
- Gemini：`contents:[{role:"user",parts:[{text:"hi"}]}]`，`generationConfig.maxOutputTokens=3000`

不支持的渠道类型（`controller/channel-test.go:108-124`）：Midjourney、MidjourneyPlus、SunoAPI、Kling、Jimeng、DoubaoVideo、Vidu、TaskPlugin（除非绑定插件且有 provider 部分）。

### 7.3 结果与副作用

**响应格式（不走统一封装）**（`controller/channel-test.go:922-952`）：

```json
{"success":false,"message":"<error>","time":0.0,"error_code":"..."}
{"success":true,"message":"","time":1.234}
```

副作用：
- 成功或失败均可能 `go channel.UpdateResponseTime(milliseconds)`（**仅在 `localErr == nil` 时**，`controller/channel-test.go:936-937`）→ 写 `channels.response_time`
- 定时健康检查会写 `channels.test_time`、按阈值自动禁用/启用（`testChannelForHealthCheck`，`allowDisable`/`disableThreshold` 参数，`controller/channel-test.go:965-1000`）
- 错误信息：接口层返回 `message`；自动测试路径通过 `service.ShouldDisableChannel(result.newAPIError)` 决定是否置状态 3（`controller/channel-test.go:980`）
- **测试请求会走计费链路**（`attachTestBillingRequestInput`，`controller/channel-test.go:571`），因此测试会计入日志/quota（对账时需剔除测试产生的消耗）

**没有独立存储"最近一次测试错误文本"的列**；错误只在响应里与（若开启）`logs(type=5)` 中。

---

## 8. 模型映射与模型枚举

### 8.1 渠道声明的模型

- `channels.models`：逗号分隔字符串（`model/channel.go:45`），如 `gpt-4o,gpt-4o-mini,claude-3-5-sonnet-20241022`
- `channels.group`：逗号分隔分组（`model/channel.go:46`），如 `default,vip`
- 写入 `abilities` 时按 (model × group) 展开（`model/ability.go:249-276`）
- `channels.model_mapping`：JSON `{"请求名":"上游名"}`，可链式（§5.3）
- 渠道编辑时若只改 `models/group/priority/weight/tag/status` → `AddAbilities/UpdateAbilities` 重建索引；`POST /api/channel/fix` 可全量修复（`controller/channel.go:379-393`）

### 8.2 `/v1/models` 聚合逻辑（`controller/model.go:233-360` `ListModels`）

1. 取用户可用分组（`getModelListGroups(c)`；令牌 `model_limits` 生效时叠加过滤，`controller/model.go:255-273`）
2. `service.GetGroupsEnabledModels(groups)` → `SELECT DISTINCT model FROM abilities WHERE enabled=1 AND group IN (...)`（`model/ability.go:43-48`）
3. 过滤：`token_model_limit` 命中的模型才保留（同前，含 `RoutingMatchModelName` 归一化名）
4. 过滤：未开启 `SelfUseModeEnabled`/用户未勾选 `AcceptUnsetRatioModel` 时，**只返回有定价配置的模型**（`helper.HasModelBillingConfig`，`relay/helper/price.go:281-293`）
5. 输出格式按请求头切换：OpenAI `{"object":"list","data":[{"id","object":"model","created","owned_by"}]}`；Anthropic（`x-api-key`+`anthropic-version`）→ `{id, created_at, display_name, type:"model"}`；Gemini（`x-goog-api-key` 或 `?key=`）→ Gemini 风格

> **对检测工具**：`GET /v1/models`（用任意有效 `sk-` 令牌）即可枚举"该实例对外可服务的全部模型名"，且已按用户分组/令牌白名单过滤 —— 这是"这个渠道能服务哪些模型"的最直接答案。若需按渠道粒度，用 `GET /api/channel/:id` 的 `models` 字段 + `abilities` 表。

### 8.3 上游模型拉取

`GET /api/channel/fetch_models/:id`（`controller/channel.go:353-377`）→ `fetchChannelUpstreamModelIDs(channel)`：**用真实 key 调上游 `/v1/models`** 并返回 ID 列表（`data: [string]`）。这是验证渠道 key 是否有效、以及发现上游真实模型集的手段。批量版 `POST /api/channel/fetch_models`（SensitiveWrite）。若渠道本身是 new-api 实例，还可走 `POST /api/ratio_sync/fetch`（Root）与 `GET /api/ratio_sync/channels`。

---

## 9. 鉴权要点（程序化登录）

### 9.1 面板鉴权（管理 API）——**不是 Cookie Session，而是 Authorization 头**

`middleware/auth.go:205-235` `classifyDashboardCredential`：
- 读 `Authorization` 头（`authorizationToken`，`middleware/auth.go:345-357`，接受裸值或 `Bearer <v>`）
- `service.ParseDashboardAccessToken(raw)`（`service/auth_token.go:107-124`）判定是否为 **内部 JWT**：要求 `iss`==`authTokenIssuer`、`aud` 含 `authTokenAudience`、`token_use ∈ {accessTokenUse, securityProofTokenUse}`
- 内部 JWT → `service.ValidateLoginSession(identity)`；否则按 **PAT（`user_access_tokens`）** 查库（`lookupAccessToken`）
- 结果落到 `c.Set("id"/"role"/"username"/"group"/"session_id"/"auth_version"/"session_version")`

角色门槛：`UserAuth()=RoleCommonUser(1)`、`AdminAuth()=RoleAdminUser(10)`、`RootAuth()=RoleRootUser(100)`（`middleware/auth.go:132-148`）。管理/root 的写操作自动落审计（`middleware/auth.go:85-95`）。

### 9.2 登录流程（可脚本化）

```
POST /api/user/login
Content-Type: application/json
{"username":"root","password":"123456"}
```

响应（`controller/user.go:198-215`）：

```json
{"message":"","success":true,"data":{
  "access_token":"<JWT>","token_type":"...","access_expires_at":<ts>,
  "session":{...},"user":{...} }}
```

同时下发 **Refresh Cookie**：名 `new_api_refresh`（`service/auth_session.go:16`），`Path=/api/user/auth`，`HttpOnly`，`SameSite=Strict`，`Secure` 由 `SESSION_COOKIE_SECURE` 决定（`service/auth_session.go:325-343`）；另有脚本可读提示 cookie `new_api_has_session=1`（`service/auth_session.go:18-23`）。

**后续调用**：`Authorization: Bearer <access_token>`（或裸值）。

登录前置/分支：
1. `PASSWORD_LOGIN_ENABLED` 必须为真（`controller/user.go:54-57`）
2. 若 `PASSWORD_LOGIN_ENCRYPTION_ENABLED=true`（默认 false）→ 必须传 `password_encrypted` + `encryption_key_id`（`controller/user.go:66-76`），公钥取 `GET /api/user/login/encryption-key`
3. 若用户开启 2FA → `success=true` 但 `data` 为 challenge，需 `POST /api/user/login/2fa`（`service.StartLoginVerification`，`controller/user.go:151-159`）
4. 若命中登录验证策略（邮箱验证等）→ `POST /api/user/login/verify`
5. Refresh：`POST /api/user/auth/refresh`（带 `new_api_refresh` cookie；`SESSION_COOKIE_SECURE=true` 时受 OriginGuard 严格校验）

### 9.3 安全验证（step-up）——读渠道明文 key 的门槛

`POST /api/channel/:id/key` 需要：
1. `RootAuth`（root 用户）
2. `CriticalRateLimit`（默认 20 次/20 分钟，`common/init.go:139-141`）
3. `SecureVerificationRequired()` → 校验请求头 **`X-Security-Proof`**（`middleware/secure_verification.go:17-35,46-50`），proof 由 `POST /api/verify` 按 scope `channel-key-read` + context（`ChannelKeyReadContext{ChannelID}`）签发，`GET /api/verify/methods` 列出可用验证方式
4. 失败错误码（`middleware/secure_verification.go:40-77`）：`SECURITY_PROOF_REQUIRED` / `SECURITY_PROOF_INVALID` / `SECURITY_PROOF_EXPIRED` / `SECURITY_PROOF_SCOPE_MISMATCH` / `SECURITY_PROOF_CONTEXT_MISMATCH` / `SECURITY_PROOF_CONSUMED` / `SECURITY_ACTION_FORBIDDEN`

返回：`{"success":true,"message":"Fetched successfully","data":{"key":"<明文，插件凭证已脱敏>"}}`（`controller/channel.go:552-554`）。

**结论：纯 API 路径拿渠道 key 需要 root + 二次安全验证（可能需邮箱/2FA/Passkey）。同机检测工具应优先直读数据库。**

### 9.4 数据面鉴权（用 sk- 令牌）

- `Authorization: Bearer sk-<48位>`；`Bearer` 可省；Anthropic 风格可用 `x-api-key`；Gemini 风格可用 `?key=`（`middleware/auth.go:538-553`）
- 令牌 IP 白名单：`allow_ips` 换行分隔 CIDR（`middleware/auth.go:600-616`）
- 用户状态必须为启用（否则 403 `AUTH_USER_BANNED`）
- 令牌 `group` 必须落在用户可用分组且存在于 `GroupRatio`（例外 `auto`）（`middleware/auth.go:641-655`）
- 只读令牌鉴权 `TokenAuthReadOnly` 允许过期/额度耗尽令牌读日志（`middleware/auth.go:459-532`）

### 9.5 为检测程序化造令牌

```
POST /api/token/
Authorization: Bearer <admin access_token>
{"name":"detector-probe","unlimited_quota":false,"remain_quota":1000000,
 "expired_time":<ts或-1>,"model_limits_enabled":false,"group":"default"}
```
返回体含新令牌 `id`；明文 key 用 `POST /api/token/:id/key` 取回（`{"success":true,"data":{"key":"<48位>"}}`，`controller/token.go:190-208`）；批量用 `POST /api/token/batch/keys`。

---

## 10. 与 one-api 的差异

对比基线：`songquanpeng/one-api` commit `8df4a2670b98266bd287c698243fff327d9748cf`（本地稀疏克隆）。

| 维度 | one-api | new-api（本 commit） |
|---|---|---|
| License | MIT | **AGPL-3.0** |
| 模块名 | `github.com/songquanpeng/one-api` | `github.com/QuantumNous/new-api` |
| 默认端口 | 3000（`common/init.go:14`） | 3000（`common/init.go:19`） |
| SQLite 默认文件 | `one-api.db` | **`one-api.db`（沿用同名）**，`SQLITE_PATH` 可覆盖 |
| SQLite 并发 | 简单 | WAL + `busy_timeout(30000)` + `_txlock=immediate`（`common/database.go:69`） |
| QuotaPerUnit | `500 * 1000.0` | `500 * 1000.0`（一致，`common/constants.go:22`） |
| 倍率常量 | 在 `common/` / `ratio_setting` | 集中在 `setting/ratio_setting/`（`model_ratio.go` `cache_ratio.go` `group_ratio.go`） |
| USD/RMB | `USD2RMB=7.3, USD=500` | 同（`model_ratio.go:13-17`） |
| `Channel` 字段 | `Other`, `Config`, `SystemPrompt` | 移除 `Config`/`SystemPrompt`；新增 `AutoBan`、`Tag`、`Setting`、`ParamOverride`、`HeaderOverride`、`Remark`、`ChannelInfo(json)`、`OtherSettings`、`StatusCodeMapping`、`OpenAIOrganization`、`TestModel`、`Priority` |
| `Channel.Group` 长度 | varchar(32) | **varchar(64)** |
| `Channel.ModelMapping` | varchar(1024) | **text** |
| `Ability` | `{Group,Model,ChannelId,Enabled,Priority}` | 增加 **`Weight`、`Tag`**；选择算法从"最大优先级随机"升级为 **priority 分层 + `weight+10` 加权随机**（`model/ability.go:120-188`） |
| `Token` | `Key char(48)`、`Models`(白名单)、`Subnet` | `Key varchar(128)`、**`ModelLimitsEnabled`+`ModelLimits`(text)**、**`AllowIps`(CIDR)**、**`Group`**、**`CrossGroupRetry`**、**`AutoGroups`**、**`AllowUserQuotaQuery`**；`UsedQuota` 增加；额度列由 bigint 改为 `int`（见下） |
| 额度类型 | `int64`（bigint） | `int`（users.quota/used_quota/request_count 均 `gorm:"type:int"`；`SKIP_64BIT_QUOTA_SCHEMA_CHECK` 可跳过 64 位校验） |
| `Log` | 无 `TokenId`/`Group`/`Ip`/`Other`/`ChannelName`；有 `ElapsedTime`(ms)、`SystemPromptReset` | 增加 **`token_id`,`group`,`ip`,`other`,`channel_name`,`upstream_request_id`**；**`use_time` 改秒**、无 `ElapsedTime`/`SystemPromptReset` |
| Log 类型枚举 | `Unknown/Topup/Consume/Manage/System/Test`(iota 0-5) | `0..7`：新增 **`Error=5`、`Refund=6`、`Login=7`**，移除 `Test` |
| 账单正文字段 | 无 | `other` JSON（含 `cache_tokens`/`cache_creation_tokens*`/倍率快照） |
| 面板鉴权 | `session` Cookie（gin sessions） | **`Authorization` 头：内部 JWT(access token) 或 PAT**；Refresh Cookie 名 `new_api_refresh` |
| 渠道 key 读取 | 列表/详情即含 key（受角色控制） | **列表与详情一律 `Omit("key")`**；明文需 `POST /api/channel/:id/key` + root + `X-Security-Proof` |
| 多 key | 无 | `ChannelInfo` 状态机（random/polling、单 key 禁用/恢复） |
| 缓存计费 | 只有 `CacheRatio`（粗粒度） | **CacheRatio + CreateCacheRatio（含 5m/1h/12h 分档）**，并在日志中逐项记录 |
| 模型定价存储 | `Model` 表列（`model_ratio` 等） | **`options` 表 JSON（`ModelRatio`/`ModelPrice`/`CacheRatio`/…）**；`Model` 表仅存元数据 |
| 缓存 | 内存/Redis 渠道缓存 | 同上 + `service.RegisterSyncTopic` 跨节点主题同步（`main.go:121-141`） |
| 细粒度权限 | 无 | **Casbin**（`casbin_rule`/`authz_roles` + `RequirePermission`，`router/channel-router.go:22-25`） |
| 订阅计费 | 无 | `subscription_plans/orders/user_subscriptions` |
| 插件体系 | 无 | `plugin-router.go` + `pluginkit/` + JS 插件（`pkg/jsplugin`），`tiered_expr` 表达式计费 |
| 其他新增 | — | PrefillGroup、Vendor、Model 元数据/模型广场、Deployments(IoNet)、Passkey、2FA、Checkin、审计日志、日志导出 NDJSON、ClickHouse 日志 |

**兼容性结论**：`channels/abilities/tokens/users/logs/redemptions/options/setups` 表名与主干列名对 one-api 兼容，检测工具可用同一套 SQLite 读取逻辑覆盖两代；主要差异在 `logs.other`、`tokens` 新列、`abilities.weight`、`Channel` 新增列与鉴权方式。

---

## 11. 同机自动发现方案（具体步骤）

### 11.1 端口扫描顺序

1. **3000**（默认）——`GET /api/status`，判定：HTTP 200 + JSON 含 `"success":true` + `data` 含 `quota_per_unit` 与 `system_name`（`controller/misc.go:51-133`）
2. 常见反代/自定义：**8080、8000、3001、3002、80、443、8788、9000**（new-api 常被置于 nginx 后）
3. 进程内网监听（无外网端口）：读 `/proc/net/tcp`（Linux）找监听端口，或按 host 探测
4. 辅助证据：`ENABLE_PPROF=true` 时 **8005** 上有 `net/http/pprof`（`main.go:201-206`）——出现即强证据

### 11.2 指纹判定（多信号加权）

| 信号 | 判定 |
|---|---|
| `GET /api/status` 200 且 body 含 `quota_per_unit` | **强**（one-api 无此字段） |
| `system_name == "New API"` 且 `theme == "default"` | 强 |
| `GET /api/setup` 返回 `{"data":{"status":bool}}` | 强 |
| `GET /` 返回内嵌前端 HTML，含 `<!--Umami QuantumNous-->` 或 `<!--Google Analytics QuantumNous-->`（`main.go:288,311`） | 强 |
| `GET /api/ratio_config` → 403 `"The ratio config API is not enabled"` | 中（接口存在性证据） |
| `GET /v1/models` 未带 key → 401 且 OpenAI 风格错误体 | 中 |
| 响应头 `Auth-Version: 864b7076dbcd0a3c01b5520316720ebf`（`middleware/auth.go:360`，仅鉴权请求） | 强（版本绑定，跨版本会变） |

### 11.3 SQLite 文件发现（按可能性顺序）

```
1) 显式 env:      SQLITE_PATH（进程 environ / docker inspect Env）
2) Docker：       docker inspect <container> → Mounts 里 ./data:/data → /data/one-api.db
                  （官方 compose 默认走 PG，需先看 SQL_DSN）
3) 进程 CWD：      /proc/<pid>/cwd/one-api.db      （裸二进制 / systemd）
4) 常见目录扫描：
     ./one-api.db, ./data/one-api.db, /data/one-api.db, /app/one-api.db,
     /opt/new-api/one-api.db, /var/lib/new-api/one-api.db, ~/one-api.db,
     /root/one-api.db, /home/*/one-api.db
   （**Docker 官方镜像 CWD=`/data`，故容器内首选 `/data/one-api.db`**）
5) 兜底：全盘 find（限 depth）匹配文件名 one-api.db / new-api.db
6) WAL：同目录 one-api.db-wal / one-api.db-shm —— 存在即说明有新写入，需一并读取
```

**判定该文件确实是 new-api 库**（只读打开，`file:...?mode=ro`）：
```sql
SELECT name FROM sqlite_master WHERE type='table'
  AND name IN ('channels','abilities','tokens','users','logs','options','setups','quota_data');
-- 期望 8 个全中；再验证：
SELECT key FROM options WHERE key IN ('ModelRatio','GroupRatio','CompletionRatio','QuotaPerUnit');
SELECT version, initialized_at FROM setups;
```
`channels` 有 `channel_info`/`settings` 列、`logs` 有 `other` 列、`tokens` 有 `model_limits`/`allow_ips` 列 → 可区分 new-api 与 one-api。

### 11.4 MySQL / PostgreSQL DSN 发现

1. `docker inspect` 环境变量取 `SQL_DSN` / `LOG_SQL_DSN`（形如 `root:123456@tcp(mysql:3306)/new-api` 或 `postgresql://root:123456@postgres:5432/new-api`）
2. 容器名探测：`mysql` / `postgres` / `new-api` / `redis`（compose 默认名），端口 **3306 / 5432 / 6379**
3. `docker ps` 过滤镜像 `calciumion/new-api:*`、`postgres:15`、`mysql:8.2`、`clickhouse/clickhouse-server:24.8`（`docker-compose.yml`）
4. 宿主进程 `new-api`/`newapi` 的 `/proc/<pid>/environ` 中 `SQL_DSN`
5. 兜底连接试探：默认凭据 `root/123456`（compose 默认，**必须在获得授权的前提下**）；库名 `new-api`
6. 表校验同 §11.3 的 `sqlite_master` 换成 `information_schema.tables`

### 11.5 无需数据库的纯 API 发现路径

若无法读库，用默认凭据登录（`root/123456`）或用户提供的凭据：

```
1) POST /api/user/login {"username":"root","password":"123456"} → data.access_token
2) GET  /api/status                                → 版本/系统名/QuotaPerUnit
3) GET  /api/channel/?p=1&page_size=100            → 渠道清单（无 key）：id/type/name/status/
     base_url/models/group/priority/weight/balance/used_quota/response_time/test_time/
     model_mapping/settings/tag/auto_ban/remark/channel_info
4) GET  /api/channel/:id                           → 单渠道详情
5) GET  /api/channel/fetch_models/:id              → 上游真实模型（用真 key，验证 key 有效性）
6) GET  /api/channel/test/:id                      → 活体测试（{success,message,time,error_code}）
7) GET  /api/channel/update_balance/:id            → 余额（部分上游支持）
8) GET  /api/group/                                → 全部分组
9) GET  /api/log/?p=1&page_size=100&type=2         → 账单（quota/prompt_tokens/completion_tokens/other）
10) GET /api/log/stat?type=2&start_timestamp=&end_timestamp= → {quota,rpm,tpm}
11) GET /api/option/                               → 全部配置含倍率（需 root）
12) GET /api/models/?p=1&page_size=100             → 模型元数据
13) POST /api/token/ + POST /api/token/:id/key     → 自建探测令牌（拿明文 key）
14) GET /v1/models (Bearer sk-...)                 → 对外可服务模型全集
```

无法经 API 取得渠道明文 key（需 root + `X-Security-Proof`），因此**推荐"数据库直读 + API 校验"双通道**：库读 key/base_url/models/mapping，API 做活体验证。

### 11.6 关键读取 SQL（只读）

```sql
-- 渠道盘点（含明文 key，需授权）
SELECT id,type,name,status,group,models,model_mapping,base_url,key,
       priority,weight,balance,used_quota,response_time,test_time,tag,auto_ban
FROM channels ORDER BY id;

-- 路由矩阵
SELECT group, model, channel_id, enabled, priority, weight
FROM abilities WHERE enabled=1;

-- 令牌盘点
SELECT id,user_id,name,key,status,remain_quota,unlimited_quota,
       model_limits_enabled,model_limits,allow_ips,group,expired_time,used_quota
FROM tokens WHERE deleted_at IS NULL;

-- 账单（含计费参数快照）
SELECT id,created_at,type,user_id,username,token_name,model_name,channel,channel_name,
       quota,prompt_tokens,completion_tokens,use_time,is_stream,"group",ip,other
FROM logs WHERE type=2 AND created_at >= ? ORDER BY created_at DESC LIMIT 500;

-- 生效定价
SELECT key,value FROM options WHERE key IN
 ('ModelRatio','ModelPrice','CompletionRatio','CacheRatio','CreateCacheRatio',
  'GroupRatio','GroupGroupRatio','QuotaPerUnit','ImageRatio','AudioRatio',
  'AudioCompletionRatio','AutomaticDisableChannelEnabled','AutomaticEnableChannelEnabled');
```

> SQLite 注意事项：用 `file:<abs>?mode=ro&_pragma=busy_timeout(30000)` 打开，勿开 `journal_mode`（WAL 由 writer 管理）；只读打开时可能读不到未 checkpoint 的 WAL —— **复制 db + wal + shm 三件套到临时目录后再读**最安全。

---

## 12. 对本检测项目的集成建议与风险

### 12.1 建议架构

```
Discovery ──┬─ Port scanner (3000 first) + /api/status fingerprint
            ├─ Container inspect (docker ps/inspect: SQL_DSN, mounts, env)
            ├─ SQLite locator (SQLITE_PATH → /proc/<pid>/cwd → known dirs → find)
            └─ DB connector (sqlite ro-copy / mysql / postgres)

Inventory ──┬─ channels+abilities → 渠道/模型/分组矩阵 + 明文 key + base_url
            ├─ tokens/users       → 账户与密钥
            └─ options            → 生效倍率 (ModelRatio/CompletionRatio/CacheRatio/QuotaPerUnit)

Verification ── /api/channel/test/:id (活体)
              ─ /api/channel/fetch_models/:id (上游模型集)
              ─ /api/channel/update_balance/:id (余额)
              ─ 自建 sk- 令牌 → /v1/models + 最小 chat 探针

Billing audit ─ logs(quota) vs 重算(§6.6) vs options 生效倍率
              ─ 聚合用 quota_data（含 cache_read_tokens / cache_creation_tokens）
```

### 12.2 必须处理的实现细节

1. **所有 API 返回 HTTP 200**：判错必须看 body 的 `success`，不能看状态码（`common/gin.go:294-340`）。例外：鉴权失败为 401/403。
2. **`sk-` 前缀与 `-` 截断**：令牌真实 key = `Bearer` 后去掉 `sk-`、再取第一个 `-` 之前的部分（`middleware/auth.go:467-472`）。自建 key 时 API 返回的是 48 位裸串，需自行加 `sk-`。
3. **渠道真名在 `channel` 列**：`logs.channel` 是列名，Go 字段是 `ChannelId`；`logs.channel_name` 是只读衍生列（`gorm:"->"`），不经查询不会被持久化。
4. **额度是 `int` 且可能饱和**：单请求上限 `math.MaxInt32`；钱包上限 `1<<53-1`（`common/quota_math.go:13-17`）。对账时需识别 `other.admin_info.quota_saturation`。
5. **`use_time` 单位是秒**（one-api 是毫秒字段 `ElapsedTime`），`response_time` 是毫秒。
6. **日志时间范围限制**：非 root 查询受 `log_max_range_days` 约束（`controller/log.go:39-55`）；root 不受限。
7. **`BATCH_UPDATE_ENABLED`** 时 `used_quota` 等聚合是批量异步落库（`main.go:194-198`），短时间内 `users.used_quota` 可能滞后；以 `logs` 求和为准。
8. **渠道测试会真实计费**：频繁 `GET /api/channel/test/:id` 会污染账单与 `used_quota`（`controller/channel-test.go:571`）。检测工具应记录自测时段并在对账时排除。
9. **上游余额只覆盖部分类型**：`updateStandardChannelBalance` 的 switch 只有 OpenAI（`/v1/dashboard/billing/subscription` + `/usage`，`balance = HardLimitUSD - TotalUsage/100`，`controller/channel-billing.go:695-703`）、AIProxy、API2GPT、AIGC2D、SiliconFlow、DeepSeek、OpenRouter、Moonshot、Sub2API、NewAPI、Custom、AdvancedCustom；**Azure 与所有未列出类型（含 Anthropic/Gemini 原生）返回 `"Not implemented yet"`**（`controller/channel-billing.go:643-680`）。故"余额"字段大面积为空是正常的。
10. **`ERROR_LOG_ENABLED` 默认 false**：错误日志默认不落库，`type=5` 可能查不到历史错误。
11. **自动禁用可被关闭**：`AutomaticDisableChannelEnabled` + 渠道 `auto_ban` 双开关（`service/channel.go:65-92`）。状态 3 不代表当前不可用（可能已恢复），需结合 `test_time`。
12. **多 key**：`channels.key` 存多行文本，`channel_info.multi_key_status_list` 记录单 key 状态；解析时按行拆分并用 map 索引对齐。
13. **`model_mapping` 不影响计费**：价格按请求名（origin/billing name）计算（`relay/helper/price.go:67-72`）。若检测目标是"实际上游成本"，需用 `logs.other.upstream_model_name` 结合上游自身定价单独估算。
14. **tiered_expr / 插件计费**：若 `billing_setting.GetBillingMode(model) == "tiered_expr"`，计费走 JS 表达式（`pkg/billingexpr`），日志 `other` 含 `billing_mode`/`expr_b64`/`billing_tier`，公式重算需解释表达式而非 §6.2 的倍率式（`relay/helper/price.go:77-79, 344-456`）。**对账模块必须处理该分支，否则会误报差异。**
15. **订阅用户**：`relayInfo.BillingSource == BillingSourceSubscription` 时扣订阅额度而非钱包（`service/quota.go:445-459`），`users.quota` 不变 → 只按 `users.quota` 对账会漏。

### 12.3 合规与风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| **读渠道明文 key 涉及凭据** | `channels.key` 是上游密钥，等同可直接盗刷 | 仅在获得书面授权时读；默认脱敏输出；不出机、不入日志 |
| **AGPL-3.0** | 若把 new-api 代码（或改编）并入分发产品，需开源 | 本检测工具应**只读数据**、不链接其代码；避免复制源码片段进产品二进制 |
| **登录默认口令** | `root/123456` 常见于公网实例；主动登录他人实例可能违法 | 仅限自有/授权环境；默认只做无鉴权指纹探测 |
| **默认弱口令基础设施** | compose 默认 PG/Redis/MySQL 密码均为 `123456` | 发现即报"高危配置"，不尝试横向利用 |
| **活体测试产生真实费用与状态变更** | `test`/`update_balance` 会写 `response_time`/`balance`，自动测试可禁用渠道 | 提供 `--dry-run`，默认不做写操作 |
| **WAL 未落盘** | 只读打开 db 可能漏账 | 复制 `.db`+`.db-wal`+`.db-shm` 后读 |
| **多节点主从** | `NODE_TYPE=slave` 从库不迁移但共享 DB；若多库分裂则数据不一致 | 记录 `system_instances`/`NODE_NAME`，同库校验 |
| **ClickHouse 日志库** | 日志在主库查不到 | 先读 `LOG_SQL_DSN`，按 §11.4 识别 ClickHouse 并改查 `new_api_logs` |
| **`options` 中定价被管理员改写** | 源码默认表 ≠ 实际定价 | 一律以 `options` 生效值为准 |

### 12.4 建议的探测"最小侵入"顺序

1. 端口 + `/api/status` + `/api/setup`（无鉴权，零副作用）
2. 容器/进程/env 侦察（
 `docker inspect`、`/proc/<pid>/environ`）→ 定位 DB 与 DSN
3. 只读 DB 直读：`options`（定价）→ `channels`+`abilities`（渠道/路由）→ `tokens`/`users`（账户）→ `logs`（账单）
4. 若获授权并需要活体证据：登录（优先用户提供的凭据，其次默认 root/123456）→ `GET /api/channel/` → `GET /api/channel/:id` → `GET /api/channel/fetch_models/:id`
5. 最后才做 `GET /api/channel/test/:id`（明确标记"我方测试消耗"）
6. 全程只读；任何写操作（改状态、建令牌）都需显式开关与用户确认

---

## 附：关键文件索引

| 主题 | 文件:行 |
|---|---|
| 默认端口 | `common/init.go:19` |
| Docker 镜像 CWD/expose | `Dockerfile`（`WORKDIR /data`、`EXPOSE 3000`、`ENTRYPOINT ["/new-api"]`） |
| SQLite 路径与 DSN | `common/database.go:46-79` |
| DB 类型判别 | `model/main.go:140-186` |
| AutoMigrate 表清单 | `model/main.go:342-376` |
| 默认 root/123456 | `model/main.go:createRootAccountIfNeed()` |
| QuotaPerUnit | `common/constants.go:22` |
| Channel 结构 | `model/channel.go:26-76` |
| Ability 结构 | `model/ability.go:18-26` |
| 渠道选择算法 | `model/ability.go:120-188` |
| Token 结构 | `model/token.go:14-37` |
| User 结构 | `model/user.go:79-115` |
| Log 结构 / 类型 | `model/log.go:58-92` |
| `other` 键清单 | `service/log_info_generate.go:103-137,314-332` |
| 计费主公式 | `service/text_quota.go:260-390` |
| 预扣公式 | `relay/helper/price.go:93-129` |
| 计费模型名解析 | `relay/helper/price.go:309-342` |
| 默认 ModelRatio | `setting/ratio_setting/model_ratio.go:28+` |
| 硬编码 CompletionRatio | `setting/ratio_setting/model_ratio.go:483-606` |
| Cache/CreateCache 默认 | `setting/ratio_setting/cache_ratio.go:7-131` |
| GroupRatio 默认 | `setting/ratio_setting/group_ratio.go:12-24` |
| 倍率落库键 | `model/option.go:156-170,672-703` |
| 渠道测试请求体 | `controller/channel-test.go:746-885` |
| 模型映射 | `relay/helper/model_mapped.go:14-69` |
| 自动禁用 | `service/channel.go:30-105`、`service/relay_error.go:62-110` |
| 余额刷新分派 | `controller/channel-billing.go:629-703` |
| 面板鉴权 | `middleware/auth.go:52-235,345-357` |
| 登录与响应 | `controller/user.go:53-215` |
| 安全验证 | `middleware/secure_verification.go:17-80` |
| 渠道路由表 | `router/channel-router.go:40-107` |
| API 路由表 | `router/api-router.go` 全文 |
| 数据面路由表 | `router/relay-router.go` 全文 |
| 统一响应 | `common/gin.go:288-340` |
| 分页参数 | `common/page_info.go:41-75` |
