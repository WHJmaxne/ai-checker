# sub2api 深度分析

> 分析对象：`https://github.com/Wei-Shaw/sub2api`（约 46,972 stars，Go）
> 快照：`git rev-parse HEAD` = `874e1b337a0d3b2c9c476454909cec1df119e8a7`
> 最后提交：`2026-12-03 17:50:23 +0800` — "Merge pull request #9158 from feeeei/feat/chat-completions-anthropic-auto-cache"
> LICENSE：GNU LGPL v3.0（`LICENSE`）
> 规模：Go 文件 3,414 个，仓库文件 4,899 个，backend 迁移 331 个 SQL 文件
> 分析方式：纯静态阅读，未执行仓库内任何代码；所有路径均为仓库相对路径（除特别注明）

---

## 1. 项目身份 / 架构 / 进程与端口

### 1.1 一句话定位
"Sub2API 一站式开源中转服务，让 Claude、Openai、Gemini、Grok 订阅统一接入"——把**订阅制账号**（Claude Pro/Max OAuth、ChatGPT Codex OAuth、Gemini/Antigravity OAuth、Grok SSO）统一封装成 OpenAI / Anthropic / Gemini 三套兼容 API，并按用户/分组/API Key 计费。

### 1.2 技术栈（`backend/go.mod`）
```
module github.com/Wei-Shaw/sub2api
go 1.27.4
entgo.io/ent v0.14.5        # ORM（schema 驱动 + 手写 SQL 迁移双轨）
github.com/gin-gonic/gin    # HTTP
redis/go-redis/v9           # 缓存/限流/调度
jackc/pgx (postgres)        # 驱动（无 sqlite/mysql 支持）
shopspring/decimal          # 金额量化
tidwall/gjson               # 流式 JSON 解析
```
- 前端：Vue + Vite（`frontend/`），**编译后 embed 进二进制**（`backend/internal/web`，`web.HasEmbeddedFrontend()`），面板与 API 同端口同源。
- 后端入口：`backend/cmd/server`（主服务），另有 `cmd/jwtgen`（签发 admin JWT）、`cmd/profit-preview`、`cmd/cleanup-ingress-reject-logs`。

### 1.3 进程模型
| 进程 | 说明 |
|---|---|
| `sub2api` | 单进程 Go 服务：HTTP(:8080) + 后台 worker（计费、调度 outbox、渠道监控、价格同步、日志清理） |
| `postgres` (PG 15+/18) | 唯一持久化数据库（无 SQLite/MySQL 支持分支） |
| `redis` (7/8) | 会话/JWT 缓存、API Key 鉴权缓存、并发槽、限流、调度快照、计费增量缓存 |

Docker 部署为 3 容器；bare-metal 为 `sub2api.service` + 系统 postgresql/redis。

### 1.4 端口矩阵
| 端口 | 组件 | 主机暴露 | 依据 |
|---|---|---|---|
| **8080/TCP** | sub2api HTTP（面板 `/` + API `/api/v1` + 数据面 `/v1`、`/v1beta`、`/antigravity/v1`） | `BIND_HOST:SERVER_PORT->8080`（默认 `0.0.0.0:8080`） | `deploy/docker-compose.yml`、`deploy/config.example.yaml:19` |
| 5432/TCP | PostgreSQL | **compose 默认不映射**（仅容器内网 `postgres:5432`） | `deploy/docker-compose.yml` 注释 |
| 6379/TCP | Redis | **compose 默认不映射** | 同上 |
| 8080 | bare-metal systemd | `Environment=SERVER_PORT=8080` | `deploy/sub2api.service` |

### 1.5 关键健康/探测端点（无需鉴权）
- `GET /health` → `{"status":"ok"}`（`backend/internal/server/routes/common.go:11`）
- `GET /setup/status` → `{"code":0,"data":{"needs_setup":false,"step":"completed"}}`（同上 `common.go:21`，是识别 sub2api 的强指纹）
- `POST /api/event_logging/batch` → 200 空响应（Claude Code 遥测黑洞，`common.go:16`）
- `GET /api/v1/settings/public`（公开设置，按 IP 限流）

---

## 2. 部署与数据位置（同机自动发现要点）

### 2.1 配置读取优先级（决定性）
`backend/internal/config/config.go:2139` `configureConfigSource()`：
```
1. $CONFIG_FILE                    （显式指定，优先级最高）
2. $DATA_DIR/config.yaml
3. /app/data/config.yaml           （Docker 固定）
4. ./config.yaml                   （CWD，bare-metal = /opt/sub2api/config.yaml）
5. ./config/config.yaml
6. /etc/sub2api/config.yaml
```
`GetDataDir()`（`backend/internal/setup/setup.go:47`）：`$DATA_DIR` → 存在且可写的 `/app/data` → `"."`（即 CWD）。

### 2.2 部署形态 × 数据落盘位置（同机发现清单）

**A. Docker Compose 命名卷（默认推荐，`deploy/docker-compose.yml`）**
- 容器名：`sub2api`、`sub2api-postgres`、`sub2api-redis`（`container_name` 固定）
- 卷：`sub2api_data` → `/app/data`；`postgres_data` → `/var/lib/postgresql/data`；`redis_data` → `/data`
- 实机路径（Linux rootful Docker）：`/var/lib/docker/volumes/<project>_sub2api_data/_data`、`/var/lib/docker/volumes/<project>_postgres_data/_data`
- **判定方法**：`docker ps --filter name=sub2api` + `docker inspect`；也可直接 `docker compose exec postgres pg_dump`。

**B. Docker Compose 本地目录版（`deploy/docker-compose.local.yml`）**
- `./data:/app/data`、`./postgres_data`、`./redis_data`（相对 deploy 目录）
- 实机路径：`<deploy目录>/data/`、`<deploy目录>/postgres_data/`

**C. Standalone（`docker-compose.standalone.yml`）**：只跑 app，PG/Redis 走外部（`extra_hosts: host.docker.internal:host-gateway`），配置来自 `.env` 的 `DATABASE_HOST/PORT`。

**D. 一键脚本 bare-metal（`deploy/install.sh` + `deploy/sub2api.service`）**
- 二进制：`/opt/sub2api/sub2api`；工作目录 `/opt/sub2api`；数据目录 `/opt/sub2api/data`
- 配置文件：`/opt/sub2api/data/config.yaml`（`GetDataDir()="."` 相对 CWD）或 `/etc/sub2api/config.yaml`
- systemd 单元：`sub2api.service`（`User=sub2api`，`ReadWritePaths=/opt/sub2api`）
- 日志：`/opt/sub2api/data/logs/sub2api.log`（见 2.5）

### 2.3 应用数据目录内容（`/app/data` 或 `/opt/sub2api/data`）
| 文件 | 说明 | 代码位置 |
|---|---|---|
| `config.yaml` | 运行配置（AUTO_SETUP 自动生成） | `setup.go:69 GetConfigFilePath()` |
| `model_pricing.json` | 价格表缓存（LiteLLM 格式） | `pricing_service.go:1857` |
| `model_pricing.sha256` | 价格表哈希 | `pricing_service.go:1862` |
| `model_pricing_overrides.json` | 可选覆盖价（`pricing.override_file`） | `deploy/config.example.yaml` |
| `logs/sub2api.log` | 文件日志（滚动 100MB×10，保留 7 天） | `pkg/logger/options.go:99` |
| `plugins/` | 本地进程插件 | `config.example.yaml` plugins.data_dir |
| `codex-instructions.md.tmpl` | 可选 Codex 提示词模板 | docker-compose 注释 |

### 2.4 数据库默认连接参数
| 项 | Docker Compose | 配置文件默认（`config.go:2329-2338`） |
|---|---|---|
| host | `postgres`（容器内网） | `localhost` |
| port | 5432 | 5432 |
| user | `POSTGRES_USER`，默认 `sub2api`（`.env.example:146`） | `postgres` |
| password | `POSTGRES_PASSWORD`，`.env.example` 占位 `change_this_secure_password` | `postgres` |
| dbname | `POSTGRES_DB`，默认 `sub2api` | `sub2api` |
| sslmode | `disable` | `prefer` |
| max_open_conns | 50（compose env） | 256 |

**Redis 默认**：host `redis`（compose）/`localhost`（config），port 6379，db 0，pool 1024（`config.go:2344-2353`）。

### 2.5 环境变量全量表（`deploy/.env.example` 摘要，节选与本检测相关项）
```
# 服务
BIND_HOST=0.0.0.0            SERVER_PORT=8080          SERVER_MODE=release
RUN_MODE=standard            # standard | simple（simple 跳过计费/余额校验！）
SERVER_H2C_ENABLED=true
# 自动安装（Docker 必须）
AUTO_SETUP=true
# 数据库
DATABASE_HOST/PORT/USER/PASSWORD/DBNAME/SSLMODE/MAX_OPEN_CONNS/...
POSTGRES_USER=sub2api  POSTGRES_PASSWORD=change_this_secure_password  POSTGRES_DB=sub2api
# Redis
REDIS_HOST/PORT/USERNAME/PASSWORD/DB/POOL_SIZE/MIN_IDLE_CONNS/ENABLE_TLS
# 管理员（首次启动创建；留空则随机生成，见 §8.3）
ADMIN_EMAIL=  ADMIN_PASSWORD=
# 安全
JWT_SECRET=   JWT_EXPIRE_HOUR=24   TOTP_ENCRYPTION_KEY=
TZ=Asia/Shanghai
# 日志
LOG_LEVEL=info LOG_FORMAT=json LOG_OUTPUT_TO_FILE=true
LOG_OUTPUT_FILE_PATH=（空=自动 ${DATA_DIR}/logs/sub2api.log）
LOG_ROTATION_MAX_SIZE_MB=100 LOG_ROTATION_MAX_BACKUPS=10 LOG_ROTATION_MAX_AGE_DAYS=7
# 数据目录（非 compose 变量，二进制读取）
DATA_DIR=<绝对路径>
CONFIG_FILE=<绝对路径>
```

### 2.6 同机自动发现"判定指纹"（可直接编码）
1. `GET http://127.0.0.1:8080/health` == `{"status":"ok"}` 且 `GET /setup/status` 返回 `needs_setup` 字段 → 强指纹。
2. `GET http://127.0.0.1:8080/api/v1/settings/public` 返回带 `payment_enabled`/`registration_enabled` 等字段的公开设置 JSON。
3. 端口扫描：`8080, 8081, 8088, 3000, 5432, 6379`（8000-8100 为主）。
4. Docker：`docker ps --format '{{.Names}}\t{{.Image}}\t{{.Ports}}' | grep -i sub2api`；镜像名固定 `weishaw/sub2api`。
5. 文件系统：查找 `/opt/sub2api/data/config.yaml`、`/app/data/config.yaml`、`/etc/sub2api/config.yaml`、`${DATA_DIR}/config.yaml`；配置内 `database:` 段给出 DB 连接串。
6. 进程：`ps aux | grep sub2api`；systemd `systemctl status sub2api`。
7. 数据库直连：`psql postgresql://sub2api:<pwd>@127.0.0.1:5432/sub2api -c "SELECT COUNT(*) FROM usage_logs"`（表存在即确认，见 §3）。

---

## 3. 数据库表结构全表清单（PostgreSQL）

迁移通过 `backend/internal/repository/migrations_runner.go`：`schema_migrations(filename, checksum, applied_at)` 表 + PostgreSQL Advisory Lock（`migrationsAdvisoryLockID = 694208311321144027`）串行化，启动时自动应用（`ApplyMigrations` 幂等）。另有 `atlas_schema_revisions` 兼容表。

**全部表（由 `backend/migrations/*.sql` 的 `CREATE TABLE` 提取，共 130+）**，按域分组：

### 3.1 核心业务表（Ent ORM 管理，`backend/ent/schema/*.go`）

**`accounts`（上游订阅账号，最重要的表之一）** — `ent/schema/account.go`
```sql
id BIGSERIAL PK
name VARCHAR(100) NOT NULL
notes TEXT
platform VARCHAR(50) NOT NULL          -- anthropic|openai|gemini|antigravity|grok|kimi|zhipu|deepseek|...
type VARCHAR(20) NOT NULL              -- oauth|setup-token|apikey|upstream|bedrock|service_account
credentials JSONB NOT NULL DEFAULT '{}'  -- 明文存储！见 §8
extra JSONB NOT NULL DEFAULT '{}'
proxy_id BIGINT → proxies(id) ON DELETE SET NULL
proxy_fallback_origin_id BIGINT
concurrency INT DEFAULT 3
load_factor INT                      -- 调度负载因子
priority INT DEFAULT 50              -- 越小越优先
rate_multiplier DECIMAL(10,4) DEFAULT 1.0  -- 账号维度计费口径（不影响用户扣费）
status VARCHAR(20) DEFAULT 'active'  -- active|error|disabled
error_message TEXT
last_used_at TIMESTAMPTZ
expires_at TIMESTAMPTZ
auto_pause_on_expired BOOLEAN DEFAULT true
schedulable BOOLEAN DEFAULT true
rate_limited_at / rate_limit_reset_at / overload_until TIMESTAMPTZ
temp_unschedulable_until TIMESTAMPTZ, temp_unschedulable_reason TEXT
session_window_start / session_window_end TIMESTAMPTZ, session_window_status VARCHAR(20)
parent_account_id BIGINT             -- spark 影子账号（不持凭据，透传母账号）
quota_dimension VARCHAR(20) DEFAULT 'global'  -- global|spark
created_at/updated_at TIMESTAMPTZ, deleted_at TIMESTAMPTZ（软删）
```
索引：platform, type, status, proxy_id, priority, last_used_at, schedulable, rate_limited_at, rate_limit_reset_at, overload_until, (platform,priority), (priority,status), deleted_at, parent_account_id

**`account_groups`（账号↔分组多对多）** — `ent/schema/account_group.go`
```sql
account_id BIGINT, group_id BIGINT, priority INT DEFAULT 50, created_at, PK(account_id, group_id)
```

**`users`（用户/管理员）** — `ent/schema/user.go` + `005_schema_parity.sql`
```sql
id BIGSERIAL PK
email VARCHAR(255) UNIQUE NOT NULL     -- 部分唯一索引 WHERE deleted_at IS NULL
password_hash VARCHAR(255) NOT NULL    -- bcrypt
role VARCHAR(20) DEFAULT 'user'        -- admin|user
balance DECIMAL(20,8) DEFAULT 0
frozen_balance DECIMAL(20,8) DEFAULT 0
concurrency INT DEFAULT 5
status VARCHAR(20) DEFAULT 'active'
username VARCHAR(100) DEFAULT ''
notes TEXT DEFAULT ''
totp_secret_encrypted TEXT             -- TOTP
totp_enabled BOOLEAN, totp_enabled_at TIMESTAMPTZ
signup_source VARCHAR(20)              -- email|linuxdo|wechat|oidc|github|google|dingtalk
last_login_at / last_active_at TIMESTAMPTZ
restrict_public_groups BOOLEAN DEFAULT false
balance_notify_enabled BOOLEAN DEFAULT true
balance_notify_threshold_type VARCHAR(20) DEFAULT 'fixed'   -- fixed|percentage
balance_notify_threshold DECIMAL(20,8)
balance_notify_extra_emails TEXT DEFAULT '[]'
total_recharged DECIMAL(20,8) DEFAULT 0
rpm_limit INT DEFAULT 0
token_version INT                      -- 改密后旧 JWT 失效
created_at/updated_at/deleted_at
```

**`api_keys`（下游 API Key，检测工具的凭证入口）** — `ent/schema/api_key.go`
```sql
id BIGSERIAL PK
user_id BIGINT NOT NULL → users(id) ON DELETE CASCADE
key VARCHAR(128) UNIQUE NOT NULL     -- 默认前缀 "sk-"（settings.api_key_prefix）
name VARCHAR(100) NOT NULL
group_id BIGINT → groups(id) ON DELETE SET NULL
status VARCHAR(20) DEFAULT 'active'
last_used_at TIMESTAMPTZ, last_used_ip
ip_whitelist JSONB DEFAULT '[]'      -- CIDR 支持
ip_blacklist JSONB DEFAULT '[]'
quota DECIMAL(20,8) DEFAULT 0        -- 总额度 USD，0=无限
quota_used DECIMAL(20,8) DEFAULT 0
expires_at TIMESTAMPTZ
rate_limit_5h / rate_limit_1d / rate_limit_7d DECIMAL(20,8) DEFAULT 0
usage_5h / usage_1d / usage_7d DECIMAL(20,8) DEFAULT 0
window_5h_start / window_1d_start / window_7d_start TIMESTAMPTZ
created_at/updated_at/deleted_at
```

**`groups`（分组 = 计费/调度/倍率的中心实体）** — `ent/schema/group.go`（字段极多，节选）
```sql
id, name VARCHAR(100), description TEXT, i18n JSONB
rate_multiplier DECIMAL(10,4) DEFAULT 1.0     -- 分组文本倍率（主要扣费因子）
peak_rate_enabled BOOLEAN, peak_start/peak_end VARCHAR(5), peak_rate_multiplier DECIMAL(10,4)
is_exclusive BOOLEAN, status VARCHAR(20), platform VARCHAR(50) DEFAULT 'anthropic'
subscription_type VARCHAR(20) DEFAULT 'standard'
daily_limit_usd / weekly_limit_usd / monthly_limit_usd DECIMAL(20,8)
default_validity_days INT DEFAULT 30
allow_image_generation / allow_batch_image_generation / image_count_billing BOOLEAN
image_rate_independent BOOLEAN, image_rate_multiplier DECIMAL(10,4)
image_price_1k / image_price_2k / image_price_4k DECIMAL(20,8)
batch_image_discount_multiplier DECIMAL(10,4) DEFAULT 0.5
batch_image_hold_multiplier DECIMAL(10,4) DEFAULT 0.6
video_rate_independent / video_rate_multiplier / video_price_480p/720p/1080p
video_model_prices JSONB, web_search_price_per_call DECIMAL(20,8)
search_price_per_1k, audio_realtime_price_per_min, audio_tts_price_per_million_chars, audio_stt_price_per_hour
long_context_pricing_enabled BOOLEAN DEFAULT true
model_pricing JSONB                   -- 分组逐模型定价，优先级高于渠道/内置
claude_code_only BOOLEAN, fallback_group_id, fallback_group_id_on_invalid_request
model_routing JSONB                   -- 模型模式 → 优先账号 ID 列表
model_routing_enabled BOOLEAN
mcp_xml_inject BOOLEAN, supported_model_scopes JSONB, sort_order INT
allow_messages_dispatch / allow_live / force_openai_fast / free_openai_fast BOOLEAN
require_oauth_only / require_privacy_set BOOLEAN
default_mapped_model VARCHAR(100), messages_dispatch_model_config JSONB
model_allowlist JSONB, codex_models_manifest_config JSONB
rpm_limit INT, max_reasoning_effort VARCHAR(20), reasoning_effort_mappings JSONB
profit_control_enabled BOOLEAN, profit_min_margin DECIMAL(10,4), profit_safety_buffer DECIMAL(10,4)
created_at/updated_at/deleted_at
```

**`usage_logs`（计费/用量流水，最重要的表）** — `ent/schema/usage_log.go` + 21 个 ALTER 迁移
```sql
id BIGSERIAL PK
-- 关联
user_id BIGINT NOT NULL → users(id)
api_key_id BIGINT NOT NULL → api_keys(id)
account_id BIGINT NOT NULL → accounts(id)
group_id BIGINT → groups(id) ON DELETE SET NULL          (003)
subscription_id BIGINT → user_subscriptions(id)          (003)
-- 模型三重身份（审计核心）
model VARCHAR(100) NOT NULL                              -- 计费用模型
requested_model VARCHAR(100)                             (077) 客户端请求名
upstream_model VARCHAR(100)                              (075) 实际转发名（映射后）
upstream_response_model VARCHAR(200)                     (194) 上游响应声明名
upstream_model_mismatch BOOLEAN                          (194) 三态：NULL=未声明
channel_id BIGINT, model_mapping_chain VARCHAR(500), billing_tier VARCHAR(50)   (084)
-- Token（4 类 + TTL 细分）
input_tokens INT DEFAULT 0
output_tokens INT DEFAULT 0
cache_creation_tokens INT DEFAULT 0
cache_read_tokens INT DEFAULT 0
cache_creation_5m_tokens / 1h_tokens INT DEFAULT 0        (009)
cache_creation_30m_tokens / 12h_tokens INT DEFAULT 0      (250, OpenAI 语义)
-- 金额（全部 DECIMAL(20,10)）
input_cost, output_cost, cache_creation_cost, cache_read_cost, total_cost, actual_cost
rate_multiplier DECIMAL(10,4) DEFAULT 1
account_rate_multiplier DECIMAL(10,4)                     -- 账号倍率快照
long_context_billing_applied BOOLEAN DEFAULT false        (174)
-- 计费类型
billing_type SMALLINT DEFAULT 0                           (005)
billing_mode VARCHAR(20)                                  (087) token|per_request|image
request_type SMALLINT DEFAULT 0                           (061) 0=unknown,1=sync,2=stream,3=wsv2,4=cyber_blocked,5=live
stream BOOLEAN, openai_ws_mode BOOLEAN DEFAULT false       (060)
native_compaction_v2 BOOLEAN DEFAULT false                (231)
-- 性能/客户端
duration_ms INT, first_token_ms INT, user_agent VARCHAR(512) (028), ip_address VARCHAR(45) (031)
inbound_endpoint VARCHAR(128), upstream_endpoint VARCHAR(128) (074)
session_id VARCHAR(255) (187)
service_tier VARCHAR(16) (070)                            -- priority|flex|...
reasoning_effort VARCHAR(20) (046), requested_reasoning_effort VARCHAR(20) (231)
upstream_request_id VARCHAR(128) (232)
-- 图片/视频
image_count INT DEFAULT 0, image_size VARCHAR(10) (029)
image_input_size/output_size VARCHAR(32), image_size_source VARCHAR(16), image_size_breakdown JSONB (136)
image_input_tokens/image_input_cost (179), image_output_tokens/image_output_cost (089)
media_type VARCHAR(16) (047)
video_count INT, video_resolution VARCHAR(10), video_duration_seconds INT (171/172)
cache_ttl_overridden BOOLEAN DEFAULT false (055)
created_at TIMESTAMPTZ DEFAULT NOW()   -- 只追加，无 updated_at
```
索引：user_id, api_key_id, account_id, group_id, subscription_id, created_at, model, requested_model, request_id, (user_id,created_at), (api_key_id,created_at), (group_id,created_at), ix_api_key_created_cost 等；迁移 `035_usage_logs_partitioning.sql` 提供分区能力。

**`user_subscriptions`（订阅额度）** — `ent/schema/user_subscription.go`
```sql
user_id, group_id, starts_at, expires_at, status VARCHAR(20) DEFAULT 'active'
daily_window_start / weekly_window_start / monthly_window_start TIMESTAMPTZ
daily_usage_usd / weekly_usage_usd / monthly_usage_usd DECIMAL(20,8) DEFAULT 0
assigned_by BIGINT, assigned_at, notes, deleted_at
```

**`user_platform_quotas`**（用户×平台三维限额）：`user_id, platform VARCHAR(32), daily/weekly/monthly_limit_usd, daily/weekly/monthly_usage_usd, *_window_start`

**`user_group_rate_multipliers`**（`047_add_user_group_rate_multipliers.sql`）：`(user_id, group_id) PK, rate_multiplier DECIMAL(10,4)` — **用户级倍率覆盖（审计"实际扣费"的关键）**

**`proxies`**：`name, protocol(http/https/socks5), host, port, username, password(明文 VARCHAR(100)), status, expires_at, fallback_mode(none|proxy|direct), backup_proxy_id, expiry_warn_days INT DEFAULT 7`

**`redeem_codes`**：`code VARCHAR(32) UNIQUE, type(balance), value DECIMAL(20,8), status(unused|used), used_by, used_at, notes, expires_at, group_id, validity_days INT DEFAULT 30`

**`promo_codes` / `promo_code_usages`**、**`announcements` / `announcement_reads`**、**`subscription_plans`**（`group_id,name,price DECIMAL(20,2),validity_days,validity_unit,for_sale,sort_order`）

**`auth_identities` / `auth_identity_channels` / `pending_auth_sessions`**（第三方登录绑定：`provider_type, provider_key, provider_subject, verified_at, issuer, metadata JSONB`）

**`scheduled_test_plans` / `scheduled_test_results`**（账号定时测试）、**`batch_image_jobs/items/events`**、**`idempotency_records`**、**`tls_fingerprint_profiles`**、**`error_passthrough_rules`**、**`composite_model_routes`**、**`user_attribute_definitions/values`**、**`security_secrets(key VARCHAR(100) UNIQUE, value TEXT)`**（存 JWT 密钥、MCP OAuth 密钥等）

### 3.2 渠道与定价表（SQL 迁移管理，非 Ent）

**`channels`（注意：这是"定价渠道"，不是上游账号！）** — `081_create_channels.sql`
```sql
id BIGSERIAL, name VARCHAR(100) UNIQUE, description TEXT, status VARCHAR(20) DEFAULT 'active'
billing_model_source VARCHAR(20) DEFAULT 'requested'   (084) requested|channel_mapped
```
**`channel_groups`**：`channel_id, group_id`（唯一：每个分组最多属于一个渠道）
**`channel_model_pricing`**：`channel_id, models JSONB, input_price/output_price/cache_write_price/cache_read_price NUMERIC(20,12), image_output_price NUMERIC(20,8), cache_write_12h_price (250)`
**`channel_pricing_intervals`**、**`channel_account_stats_*`**（渠道按账号统计定价）
**`groups.model_pricing` JSONB** 与 **`groups.model_routing` JSONB** 构成分组级定价/路由。

### 3.3 运维/监控/日志表
| 表 | 关键列 |
|---|---|
| `ops_error_logs` | `request_id, client_request_id, user_id, api_key_id, account_id, group_id, client_ip inet, platform, model, request_path, stream, user_agent, error_phase, error_type, severity, status_code, is_business_limited, error_message, error_body, error_source, error_owner, account_status, upstream_status_code, upstream_error_message/detail, provider_error_code/type, network_error_type, retry_after_seconds, duration_ms, time_to_first_token_ms, auth/routing/upstream/response_latency_ms, **request_body JSONB, request_headers JSONB**, request_body_truncated, request_body_bytes, is_retryable, retry_count, created_at` |
| `ops_retry_attempts` | 重试审计（source_error_id, mode, pinned_account_id, status, result_*) |
| `ops_system_metrics`, `ops_metrics_hourly/daily`, `ops_alert_rules/events/silences`, `ops_job_heartbeats`, `ops_ingress_reject_aggregates`, `ops_system_logs`, `ops_system_log_cleanup_audits` | 监控聚合 |
| `channel_monitors` | `name, provider(openai/anthropic/gemini/grok/antigravity/kimi/zhipu/deepseek/minimax/opencode_go), check_mode(probe/quota/quota_probe), account_id, api_mode(chat_completions/responses), endpoint VARCHAR(500), **api_key_encrypted VARCHAR(255)（AES-256-GCM）**, primary_model, extra_models JSONB, group_name, enabled, interval_seconds(15..3600), jitter_seconds, last_checked_at, created_by, template_id, extra_headers JSONB, body_override_mode, body_override JSONB` |
| `channel_monitor_histories` | `monitor_id, model, status ENUM(operational\|degraded\|failed\|error), latency_ms, ping_latency_ms, message VARCHAR(500), quota JSONB, checked_at` |
| `channel_monitor_daily_rollups`, `channel_monitor_request_templates`, `channel_monitor_v2_*`（metrics_1m/rollup, latency_histograms, error_metrics, user_metrics, watermarks, config） | V2 被动聚合（基于真实流量，非探活） |
| `usage_dashboard_hourly/daily` + `_users` 变体、`usage_group_daily_rollups`、`usage_dashboard_aggregation_watermark` | 用量聚合（detector 取统计最快路径） |
| `audit_logs`（`180_audit_logs.sql`） | `actor_user_id, actor_email, actor_role, auth_method, credential_masked, action, method, path, request_id, client_ip, user_agent, request_body TEXT, status_code, latency_ms, extra JSONB` — 管理面操作审计，**保留天数默认 180**（`SettingKeyAuditLogRetentionDays`） |
| `prompt_audit_jobs` / `prompt_audit_events`（181/182） | `request_id, user_id, username_snapshot, user_email_snapshot, api_key_id, api_key_name_snapshot, group_id, group_name, provider, endpoint, protocol, model, prompt_hash, **redacted_preview TEXT**, prompt_length, message_count, stage, status, decision(pass/flag/critical), risk_level, action(Allow/Warn/Block), categories JSONB, matched_scanners, scanner_scores, scanner_evidence, scanner_backend, latency_ms` |
| `content_moderation_logs` | 风控命中日志（含 matched_keyword） |
| `payment_orders`, `payment_audit_logs`, `payment_provider_instances` | 充值/支付 |
| `deleted_api_key_audits`, `scheduler_outbox`, `usage_billing_dedup(_archive)`, `usage_cleanup_tasks`（`filters JSONB, deleted_rows, status, created_by, canceled_by`）, `auth_cache_invalidation_outbox` | 辅助 |
| `passkey_credentials`, `user_avatars`, `user_affiliates`, `user_affiliate_ledger`, `plugin_installations/bindings` | 其他 |

---

## 4. 管理 API 全量清单（前缀 `/api/v1`）

### 4.1 鉴权机制（三种并存，`backend/internal/server/middleware/admin_auth.go:29-90`）
```go
// 优先级 1：Admin API Key（遗留全局密钥）
x-api-key: <key>            // settings 表 key='admin_api_key'，格式 "admin-" + 64 hex（AdminAPIKeyPrefix="admin-"）
// 优先级 2：Scoped Admin Key（权限管理密钥）
x-api-key: adm_sc_...       // settings/scoped_admin_api_keys，逐路由 policy 校验 + 每请求查库
// 优先级 3：JWT（管理员角色）
Authorization: Bearer <jwt> // role == admin；校验 token_version + 会话绑定(IP/UA)
// WebSocket 专用
Sec-WebSocket-Protocol: sub2api-admin, jwt.<token>
```
- **默认无预置密钥**：`AUTO_SETUP` 时若 `ADMIN_EMAIL/ADMIN_PASSWORD` 为空 → 随机生成（`generateAdminEmail()` = `admin-<12hex>@sub2api.local`，密码 32 hex），只在标准输出打印一次（`setup.go:442-447`）。
- **admin_api_key 只能"轮换"不能新建**（`setting_features.go:568 GenerateAdminAPIKey`：`ReplaceExistingAdminAPIKey`，不存在则 403）。
- 管理面全部路由经过：`adminAuth` → `panelRateLimiter.Global()` → `auditLog` → `AdminComplianceGuard`。
- 敏感操作（导出凭据/备份/插件/代理导出/密钥轮换/S3 配置）额外要求 **step-up 2FA**（`stepUpAuth`，需先 `POST /api/v1/user/totp/step-up`）。

### 4.2 登录/会话（`routes/auth.go`）
| Method | Path | 说明 |
|---|---|---|
| POST | `/api/v1/auth/login` | `{"email","password"}` → JWT；限流 20/min；2FA 时返回需二次验证 |
| POST | `/api/v1/auth/login/2fa` | `{"email","code"}` (TOTP) |
| POST | `/api/v1/auth/register` | 5/min |
| POST | `/api/v1/auth/refresh` | refresh token（30 天），30/min |
| POST | `/api/v1/auth/logout`、`/auth/revoke-all-sessions` | 会话撤销 |
| GET | `/api/v1/auth/me` | 当前用户 |
| POST | `/api/v1/auth/passkey/login/begin`、`/finish` | Passkey |
| POST | `/api/v1/user/totp/step-up` | 敏感操作的临时授权窗口 |

### 4.3 核心管理端点（`routes/admin.go`，全部需 admin 鉴权）
**账号（`/admin/accounts`）**— 检测工具最重要的一组
```
GET    /admin/accounts                         ?page&page_size&platform&type&status&search&group&privacy_mode&sort_by&sort_order&lite
GET    /admin/accounts/:id
POST   /admin/accounts                         创建（body 见 §8.4）
PUT    /admin/accounts/:id
DELETE /admin/accounts/:id
POST   /admin/accounts/:id/test                SSE 流式账号连通性测试（见 §7）
POST   /admin/accounts/:id/refresh             刷新 OAuth token
POST   /admin/accounts/:id/recover-state       统一恢复运行时状态
POST   /admin/accounts/:id/refresh-tier        刷新订阅档位
POST   /admin/accounts/:id/clear-error         清除错误状态
POST   /admin/accounts/:id/clear-rate-limit    清除限流
POST   /admin/accounts/:id/reset-quota         重置配额
POST   /admin/accounts/:id/schedulable         设置可调度（body: {"schedulable":bool}）
GET    /admin/accounts/:id/temp-unschedulable  / DELETE 同上
GET    /admin/accounts/:id/stats               账号统计
GET    /admin/accounts/:id/usage               ?start_date&end_date
GET    /admin/accounts/:id/today-stats
POST   /admin/accounts/usage/batch             批量用量
POST   /admin/accounts/today-stats/batch       批量今日
GET    /admin/accounts/:id/models              可用模型
POST   /admin/accounts/:id/models/sync-upstream 同步上游模型
GET    /admin/accounts/models/sync-upstream-preview
GET    /admin/accounts/data                    **导出全量账号（含明文 credentials）**，step-up 必需
POST   /admin/accounts/data                    导入（body: {"data":{...},"skip_default_group_bind":bool}）
POST   /admin/accounts/batch                   /bulk-update /batch-delete /batch-refresh /batch-clear-error
POST   /admin/accounts/batch-update-credentials
POST   /admin/accounts/:id/duplicate
POST   /admin/accounts/import/codex-session    Codex session JSON 导入
POST   /admin/accounts/sync/crs , /sync/crs/preview   从 claude-relay-service 同步
GET    /admin/accounts/upstream-billing-rates  上游计费费率
GET/PUT /admin/accounts/upstream-billing-probe/settings ; POST /upstream-billing-probe/batch|/:id/upstream-billing-probe
GET/PUT /admin/accounts/:id/ollama-cloud-usage[...] , /opencode-go-usage[...] , /grok-media-eligibility
GET    /admin/accounts/:id/claude/reset-credits ; POST .../someone/redeem
POST   /admin/accounts/generate-auth-url /generate-setup-token-url /exchange-code /cookie-auth ...
POST   /admin/openai/*        (generate-auth-url/exchange-code/refresh-token/create-from-oauth/create-from-codex-pat/accounts/:id/quota)
POST   /admin/gemini/oauth/* , /admin/antigravity/oauth/* , /admin/grok/oauth|sso-to-oauth|accounts/:id/quota
GET    /admin/cn-providers/accounts/:id/quota | /balance
```
**分组（`/admin/groups`）**：`GET "" | /all | /usage-summary | /capacity-summary | /live-capability`、`GET/POST/PUT/DELETE /:id`、`POST /:id/duplicate`、`GET /:id/stats`、`GET/PUT/DELETE /:id/rate-multipliers`、`GET /:id/api-keys`、`GET/POST/PUT/DELETE /:id/composite-routes`、`PUT /sort-order`
**用户（`/admin/users`）**：`GET "" | /:id`、`POST "" | /:id/balance`（改余额）、`GET /:id/api-keys | /:id/usage | /:id/balance-history | /:id/rpm-status`、`POST /:id/replace-group`、`PUT /:id`、`DELETE /:id`、`POST /batch-concurrency|batch-limits|batch-disable`、`GET/PUT /:id/platform-quotas`
**用量（`/admin/usage`）**：
```
GET /admin/usage          ?page&page_size&user_id&api_key_id&account_id&group_id&model&start_date&end_date&timezone&request_type&stream&billing_type&billing_mode&exact_total&sort_by&sort_order
GET /admin/usage/stats    ?同上聚合维度
GET /admin/usage/search-users?q=   GET /admin/usage/search-api-keys?q=
GET/POST /admin/usage/cleanup-tasks ; POST /admin/usage/cleanup-tasks/:id/cancel
```
**仪表盘（`/admin/dashboard`）**：`GET /snapshot-v2|/stats|/realtime|/trend|/models|/groups|/api-keys-trend|/users-trend|/users-ranking`、`POST /users-usage|/api-keys-usage`、`GET /user-breakdown`
**渠道（`/admin/channels`）**：`GET "" | /model-pricing | /pricing/sync-models | /:id`、`POST ""`、`PUT/DELETE /:id`
**渠道监控（`/admin/channel-monitors`）**：`GET/POST ""`、`GET/PUT/DELETE /:id`、`POST /:id/duplicate | /:id/run`、`GET /:id/history`；模板 `/admin/channel-monitor-templates`；V2 `/admin/channel-monitor-v2/{config,dimensions,snapshot,models,matrix,errors,users}`
**定时测试**：`POST/PUT/DELETE /admin/scheduled-test-plans[/:id]`、`GET /:id/results`、`GET /admin/accounts/:id/scheduled-test-plans`
**设置（`/admin/settings`）**：`GET/PUT ""`、`GET /admin-api-key`、`POST /admin-api-key/regenerate`、`DELETE /admin-api-key`、`GET/POST/PUT/DELETE /admin-api-keys[/:id]`（scoped）、`GET/PUT /overload-cooldown|/rate-limit-429-cooldown|/openai-images-oauth-unavailable-cooldown|/registration-email-blacklist|/panel-rate-limit|/stream-timeout|/rectifier|/beta-policy|/web-search-emulation`、`POST /test-smtp|/send-test-email`
**其他**：`/admin/ops/*`（concurrency/user-concurrency/account-availability/realtime-traffic/alert-rules/alert-events/errors/request-errors/upstream-errors/requests/system-logs/dashboard/*）、`/admin/audit-logs`、`/admin/backups/*`、`/admin/data-management/*`、`/admin/plugins/*`、`/admin/proxies/*`、`/admin/redeem-codes/*`、`/admin/promo-codes/*`、`/admin/subscriptions/*`、`/admin/announcements/*`、`/admin/risk-control/*`、`/admin/prompt-audit/*`、`/admin/affiliates/*`、`/admin/system/{version,check-updates,update,restart}`、`/admin/compliance`

### 4.4 用户面（JWT，检测工具可作为"用户"集成）
| Method | Path | 说明 |
|---|---|---|
| GET | `/api/v1/keys` | 列出自己的 API Key |
| POST | `/api/v1/keys` | 创建 Key（返回完整 sk- key） |
| GET/PUT/DELETE | `/api/v1/keys/:id` | |
| GET | `/api/v1/user/profile` | 余额/并发等 |
| GET | `/api/v1/user/api-keys/:id/usage/daily` | 按日用量 |
| GET | `/api/v1/usage` | 自己的用量明细（同 admin 过滤参数） |
| GET | `/api/v1/usage/errors`、`/usage/errors/:id` | 错误记录（受开关 `user_error_view_allowed` 控制，默认关） |
| GET | `/api/v1/usage/dashboard/{stats,trend,models,snapshot-v2}` | |
| GET | `/api/v1/groups/available`、`/groups/rates` | 可用分组与倍率 |
| GET | `/api/v1/subscriptions[/active,/progress,/summary]` | |
| GET | `/api/v1/channels/available`、`/api/v1/channel-monitors[/:id/status]` | 渠道视图 |
| POST | `/api/v1/redeem`、GET `/redeem/history` | 卡密 |

### 4.5 响应信封（`backend/internal/pkg/response/response.go:16`）
```json
{"code":0,"message":"success","reason":"","metadata":{},"data":{...}}
// 分页：data = {"items":[...],"total":N,"page":1,"page_size":20,"pages":M}
```

---

## 5. 数据面 API（兼容协议细节）

### 5.1 路由总表（`backend/internal/server/routes/gateway.go`）
**Anthropic 兼容（默认平台路由）**
```
POST /v1/messages                       → Gateway.Messages（anthropic 分组）或 OpenAIGateway.Messages（openai/grok 分组，协议桥接）
POST /v1/messages/count_tokens          → 按平台分流
GET  /v1/models , /v1/models/:model     ?client_version= → Codex manifest 格式
GET  /v1/usage , /v1/sub2api/billing    Key 额度/计费倍率
POST /v1/live , GET /v1/live/:call_id   OpenAI Live
```
**OpenAI 兼容**
```
POST /v1/chat/completions   (+ 别名 /chat/completions，无 /v1 前缀)
POST /v1/responses , /v1/responses/*subpath , /responses(+别名)   GET /v1/responses（WebSocket）
POST /v1/embeddings（仅 openai 平台）    POST /v1/alpha/search
POST /v1/images/generations|edits|*/async|batches/*, GET /v1/images/tasks/:task_id
POST /v1/videos[/generations|/edits|/extensions], GET /v1/videos/*（Grok）
POST /v1/tts|/stt|/custom-voices|/realtime , POST /v1/web_search , /v1/x_search（Grok）
POST /v1/systemone , /v1/alpha/search
POST /v1/contents/generations/tasks（Seedance，别名 /api/v3 /v3 /v1 和根路径）
/backend-api/codex/{responses,alpha/search,models,realtime/calls,:call_id}   （Codex CLI 直连）
```
**Gemini 兼容**
```
GET  /v1beta/models , /v1beta/models/:model
POST /v1beta/models/*modelAction        （{model}:{action} 形式，:generateContent/:streamGenerateContent/:countTokens/...）
POST/GET/PATCH/DELETE /v1beta/cachedContents[/:cacheID]   （显式上下文缓存，网关自管资源）
```
**Antigravity 专用（强制平台）**
```
/antigravity/models
/antigravity/v1/{messages,messages/count_tokens,models,usage}
/antigravity/v1beta/models[/:model|/*modelAction]
```
所有数据面路由的中间件链：`groupBodyLimit → clientRequestID → opsErrorLogger → endpointNorm → apiKeyAuth → groupModelAllowlist → rejectConflictingFields → compositeTarget → requireGroupAnthropic/Google`。

### 5.2 API Key 鉴权（`middleware/api_key_auth.go`）
- 取值优先级：`Authorization: Bearer <key>` > `x-api-key: <key>` > `x-goog-api-key`（Gemini 优先）；query `api_key=` 已废弃（返回 400 `api_key_in_query_deprecated`）。
- API Key 格式：默认 `sk-` 前缀（设置 `api_key_prefix`），长度上限 `MaxAPIKeyCredentialBytes`。
- 校验内容：Key 存在未删、`status=active`、未过期、IP 白/黑名单（支持 CIDR）、分组存在、用户 active、余额/额度充足（standard 模式）。
- 缓存：Redis `apikey:auth:<hash>`（`repository/api_key_cache.go:19`）；限流 `apikey:ratelimit:`、`apikey:rate:`；并发槽 `concurrency:api_key:*`。
- 错误格式按协议分流（`middleware/middleware.go:105-140`）：
  - Anthropic：`{"type":"error","error":{"type":"api_error|not_found_error|permission_error","message":"..."}}`
  - OpenAI：`{"error":{"message":"...","type":"insufficient_quota","param":null,"code":"insufficient_quota"}}`
  - Google：`{"error":{"code":403,"message":"...","status":"PERMISSION_DENIED"}}`

### 5.3 模型路由（请求 → 上游账号）
1. **平台判定**：`getGroupPlatform(c)` 读 API Key 绑定的 `groups.platform`（`gateway.go:559`）。`composite` 平台由 `CompositeRouteResolver` 按 body 中的 `model` 解析目标平台（`compositeTargetPlatformMiddleware`，`gateway.go:572`）。
2. **模型白名单**：`groups.model_allowlist` JSONB（同时约束 `/v1/models` 列表与请求准入）。
3. **合成模型路由**：`composite_model_routes` 表 + `groups.model_routing`（`{模型模式: [优先账号ID]}`），命中后改写请求体中的 model（`RewriteCompositeRequestModel`）。
4. **账号选择**：`GatewayService.SelectAccountForModelWithExclusions` / `SelectAccountWithLoadAwareness`（`service/gateway_scheduling.go`）→ 候选池 = 分组下 accounts（`account_groups`），过滤：`schedulable`、`status=active`、未 `rate_limited`/`overload`/临时不可调度、未过期、并发未满、模型在账号 `credentials.model_mapping` 内支持、`require_oauth_only`/`require_privacy_set`、利润控制（`profit_control_enabled` 时 `U <= D*(1-margin-buffer)`）；排序按 `priority` + 负载（`load_factor`）+ 粘性会话（session hash）。Redis 调度快照 + `scheduler_outbox` 保证多实例一致。
5. **模型映射**：命中账号后按 `credentials.model_mapping`（`{"请求名":"上游名"}`）改写请求 model；支持通配符（`account.go:966 resolveRequestedModelInMapping`）。
6. **计费模型确定**（`gateway_usage_billing.go:927 recordUsageBillingModel`）：`channel.billing_model_source=requested|channel_mapped` → composite 别名按实际转发模型计费 → 兜底回退。

### 5.4 转发头与请求变换
- 出站头：按平台伪造/透传（Claude OAuth 需 `anthropic-beta`、`user-agent`、TLS 指纹伪装 `tls_fingerprint_profiles`；Codex 需 `chatgpt-account-id`/`originator` 等，见 `openai_codex_*`）。
- 账号级头覆盖：`credentials.header_overrides`（`account_header_override.go`）。
- `x-api-key`/`Authorization` 客户端头不会转发到上游（替换为账号凭据）。
- SSE 流式：原样透传上游 SSE，必要时注入 `message_start`/`ping`（`gateway_handler.go:2418`）；`stream_options.include_usage` 由上游 usage 帧驱动计费。
- 请求体读取一次并缓存（`httputil.ReadRequestBodyWithPrealloc`），保证计费读到的 model 与实际转发的 model 一致；`RejectConflictingRequestFields` 拒绝同名字段取值不一致的请求（防计费/转发分叉）。

### 5.5 缓存 token 字段（协议映射本体）
- **Anthropic 原生**（`pkg/apicompat/types.go:214 AnthropicUsage`）：
  `input_tokens`、`output_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`cache_creation.{ephemeral_5m_input_tokens, ephemeral_1h_input_tokens}`、`output_tokens_details.thinking_tokens`
  兼容别名：`prompt_tokens`、`cached_tokens`、`prompt_tokens_details.cached_tokens`、`prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`（Kimi/GLM/DeepSeek 风格）
- **OpenAI 原生**：`prompt_tokens`、`completion_tokens`、`prompt_tokens_details.cached_tokens`；缓存写 `cache_creation_30m_tokens`/`cache_creation_12h_tokens`（OpenAI 两桶互斥且穷尽，`billing_service.go:1984 openAICacheCreationTTLCost`）
- **归一化优先级**（`service/gateway_forward_as_responses.go:333 mergeAnthropicUsage`）：
  `cache_read_input_tokens` → `cached_tokens` → `prompt_tokens_details.cached_tokens` → `prompt_cache_hit_tokens`
- **Gemini**：`promptTokenCount`/`candidatesTokenCount` + `cachedContentTokenCount`；显式缓存另按 token·小时计存储费（`gemini_cache_storage_pricing.go`）

### 5.6 流式与错误格式
- Anthropic SSE：标准 `message_start → content_block_start/delta/stop → message_delta(usage) → message_stop`；`message_delta.usage` 携带 `input_tokens/output_tokens/cache_*`。
- OpenAI SSE：`data: {...}\n\n`，末帧 `data: [DONE]`；usage 帧受 `stream_options.include_usage` 控制。
- 错误透传：`error_passthrough_rules` 表决定哪些上游错误原样返回客户端（默认改写为统一格式以免泄露上游信息）。
- 上游 529 → `groups`/账号进入 `overload_until` 冷却；429 → `rate_limit_reset_at`（可配 `rate-limit-429-cooldown`）。

---

## 6. 计费与额度算法（逐公式）

### 6.1 定价数据源（三级）
1. 远程目录（默认 `https://raw.githubusercontent.com/Wei-Shaw/model-price-repo/main/model_prices_and_context_window.json`，`config.go:2460`），24h 更新 + 10min 哈希检查；
2. 本地缓存 `<pricing.data_dir>/model_pricing.json`（默认 `./data/model_pricing.json`）；
3. 内置兜底 `backend/resources/model-pricing/model_prices_and_context_window.json`（LiteLLM 格式）+ 硬编码 fallback（`billing_service.go:356 initFallbackPricing`）。
覆盖优先级：**分组 `groups.model_pricing` > 渠道 `channel_model_pricing` / `channel_pricing_intervals` > 默认目录/兜底**（`model_pricing_resolver.go`）。

价格字段（LiteLLM JSON 键，`pricing_service.go:263`）：
`input_cost_per_token`、`output_cost_per_token`、`cache_creation_input_token_cost`、`cache_read_input_token_cost`、`cache_creation_input_token_cost_above_1hr`、`input_cost_per_token_priority`、`output_cost_per_token_priority`、`cache_read_input_token_cost_priority`、`cache_creation_input_token_cost_priority`、`output_cost_per_image`、`output_cost_per_image_token`、`input_cost_per_image_token`、`cache_read_input_image_token_cost`、`long_context_input_token_threshold`、`long_context_input_cost_multiplier`、`long_context_output_cost_multiplier`、`cache_storage_cost_per_token_per_hour`、`supports_service_tier`、`litellm_provider`、`mode`

### 6.2 Token 成本核心（`backend/internal/service/billing_service.go:1830 computeTokenBreakdown`）
```go
// 输入（文本 / 图片拆分）
bd.InputCost      = float64(tokens.InputTokens) * inputPrice          // :1915
bd.ImageInputCost = float64(imageInputTokens) * imageInputPrice       // :1913（未配置则回退 inputPrice）

// 输出
bd.OutputCost      = float64(textOutputTokens) * outputPrice          // :1923
bd.ImageOutputCost = float64(tokens.ImageOutputTokens) * imgPrice     // :1930

// 缓存创建（三档 TTL 优先）
bd.CacheCreationCost = s.computeCacheCreationCost(...)                // :1935
//   OpenAI 30m/12h：openAICacheCreationTTLCost → a*shortPrice + b*longPrice   (:1984)
//   Anthropic 5m/1h：cacheCreation5m*CacheCreation5mPrice + cacheCreation1h*CacheCreation1hPrice  (:1961)
//   否则：tokens.CacheCreationTokens * CacheCreationPricePerToken

// 缓存读取（含图片缓存独立价）
bd.CacheReadCost = float64(tokens.CacheReadTokens) * cacheReadPrice   // :1937

// 汇总与倍率
bd.TotalCost  = InputCost + ImageInputCost + OutputCost + ImageOutputCost + CacheCreationCost + CacheReadCost  // :1951
bd.ActualCost = bd.TotalCost * rateMultiplier                          // :1953  ← 用户实际扣费
```
**倍率合成链**：`serviceTier 倍率`（priority/flex，`configuredServiceTierMultiplier`）→ `长上下文整次会话倍率`（`LongContextInputMultiplier`/`OutputMultiplier`，输入与 cache_read 同乘）→ `reasoning effort 倍率`（`ReasoningEffortMultipliers`）→ `渠道时段倍率`（`resolvedChannelTimeMultiplier`）→ `DeepSeek 峰谷 ×2`（默认价卡时）→ 最后乘 `rateMultiplier`。

**`rateMultiplier` 的解析**（`gateway_usage_billing.go:907 recordUsageMultipliers`）：
```go
multiplier = cfg.Default.RateMultiplier                  // 兜底
if apiKey.GroupID != nil && apiKey.Group != nil {
    multiplier = apiKey.Group.RateMultiplier             // groups.rate_multiplier
    if user != nil {
        multiplier = ResolveUserGroupRateMultiplier(user.ID, *apiKey.GroupID, multiplier)  // user_group_rate_multipliers 覆盖
    }
}
multiplier, imageMultiplier = computePeakAwareMultipliers(apiKey, multiplier, pricingAt)   // 高峰时段叠加
```

**长上下文**：`shouldApplySessionLongContextPricing`（`billing_service.go:2220`）当 `totalContext > LongContextInputThreshold` 时对**整次会话**的 input/output/cache_read 乘倍率；`LongContextBillingApplied` 记录标志位。

**审计口径（"应扣 vs 实扣"）**：
- `total_cost` = 未乘分组倍率的原始成本；
- `actual_cost` = `total_cost × rate_multiplier`（用户被扣金额）；
- `rate_multiplier` 列 = 实际生效的分组/用户倍率快照；
- `account_rate_multiplier` 列 = 账号侧倍率快照（`AccountQuotaCost = TotalCost × account_rate_multiplier`，`gateway_usage_billing.go:347`）；
- 四个分项列（input/output/cache_creation/cache_read cost）与 token 列一一对应，可逐项复算。

### 6.3 幂等与量化（`service/usage_billing.go`）
- 每笔扣费以 `request_id` + `request_fingerprint`（user|account|api_key|type|model|tokens|costs 的 hash）写入 `usage_billing_dedup`，重复请求不二次扣费（`ErrUsageBillingRequestConflict`）。
- 金额统一量化到 `NUMERIC(20,8)`（`QuantizeUsageBillingAmount`，half-away-from-zero，与 PostgreSQL NUMERIC 一致），避免 `balance -=` 与 `quota_used +=` 双向舍入误差。

### 6.4 非 token 计费
- **按次**（`BillingModePerRequest`，`billing_service.go:2023 calculatePerRequestCost`）：`unitPrice × units × rateMultiplier`；按 `SizeTier` 或上下文档位取价。
- **图片**：`CalculateImageCost`（:2450）按 `image_size`（1k/2k/4k）与 `image_count`；分组可 `image_rate_independent` 独立倍率；批量图 `batch_image_discount_multiplier`（默认 0.5）折扣 + `batch_image_hold_multiplier`（默认 0.6）预冻结。
- **视频**：`CalculateVideoCost`（:2482）按分辨率（480p/720p/1080p）× 秒数。
- **搜索**：`CalculateWebSearchCost`（:2349，默认 $0.01/次）、`CalculateSearchCost`（per 1k calls）。
- **语音**：`CalculateAudioCost`（:2406）realtime/分钟、TTS/百万字符、STT/小时。
- **Gemini 显式缓存存储**：`CacheStoragePricePerTokenHour`（:1544）tokens × 小时数。

### 6.5 额度/限流拦截顺序（下游）
1. 用户余额 `users.balance`（可负）；
2. API Key 总额度 `api_keys.quota/quota_used`（0=无限）；
3. API Key 滚动窗口 `rate_limit_5h/1d/7d` + `usage_*`；
4. 订阅 `user_subscriptions.{daily,weekly,monthly}_limit_usd` + `*_usage_usd`；
5. 用户×平台 `user_platform_quotas`；
6. 分组 `{daily,weekly,monthly}_limit_usd`；
7. RPM：`groups.rpm_limit` 优先，回退 `users.rpm_limit`；
8. 并发：`users.concurrency`、`accounts.concurrency`。
`RUN_MODE=simple` 时 2~7 全部跳过（只保留可选 Key 限流，`simple_mode_key_rate_limit_enabled`）——审计时必须先确认 run_mode。

---

## 7. 已有健康检查 / 渠道测试机制

### 7.1 账号测试（手动，SSE 流式）
`POST /api/v1/admin/accounts/:id/test`（`handler/admin/account_handler.go:1299`）
```json
// 请求（可空 body）
{"model_id":"claude-sonnet-4-6","prompt":"hi","mode":"chat|responses|...","image_data_url":"...","audio_data_url":"..."}
// 响应：text/event-stream，事件类型
{"type":"test_start","model":"..."} → {"type":"content","text":"..."} → {"type":"test_complete","success":true}
// 失败：{"type":"test_error","message":"..."}
```
按平台分流实现：`service/account_test_service.go:364 TestAccountConnection` → `testOpenAIAccountConnection` / `testGeminiAccountConnection` / `testGrokAccountConnection` / `routeAntigravityTest` / `testCNProvider*Connection`。默认模型 `claude.DefaultTestModel = "claude-sonnet-4-6"`（`pkg/claude/constants.go:257`）。测试成功会调用 `RecoverAccountAfterSuccessfulTest` 自动解除限流/错误态。

### 7.2 渠道监控（定时探活，独立于账号）
- 表 `channel_monitors`（见 §3.3），调度器 `channelMonitorRunner`，并发 5。
- 探活模式 `check_mode=probe`：向 `endpoint + provider 路径` 发一次 LLM 请求：
  - 路径常量（`channel_monitor_const.go`）：OpenAI/Kimi/DeepSeek/Grok `/v1/chat/completions`；智谱 `/api/paas/v4/chat/completions`；OpenAI Responses `/v1/responses`；Anthropic `/v1/messages`；Gemini `/v1beta/models/%s:generateContent`
  - **同时发 `max_tokens: 50` 的算术 challenge**（`monitorChallengeMin=1`~`max=50`）作为强验证；超时 45s；`HEAD` ping origin 超时 8s。
  - 状态机：`operational`（成功且 < 6s）→ `degraded`（成功但 > 6s，或配额 > 90%）→ `failed`（HTTP/业务失败）→ `error`（内部错误）；写 `channel_monitor_histories`（`latency_ms`、`ping_latency_ms`、`message ≤500B`、`quota JSONB`）。
  - 历史保留 30 天明细 + 30 天日聚合（`monitorHistoryRetentionDays`）。
- 仅配额模式 `quota`（零 LLM 成本）：复用账号侧用量服务（`channel_monitor_quota_fetcher.go`），关联 `account_id`；配额缓存 TTL 5min，失败负缓存 60s。
- V2 模式：不做主动探活，改为对**真实流量**做 1m/rollup 聚合（`channel_monitor_v2_metrics_*` 等表），`channel_monitor_mode=v2` 才启用（`channel_monitor_enabled` + `channel_monitor_mode` 两个 settings 开关，`routes/admin.go:879-911`）。

### 7.3 账号状态字段（"渠道状态"语义）
| 字段 | 含义 |
|---|---|
| `status` | `active` / `error` / `disabled`（管理显式设置） |
| `schedulable` | 调度开关（token 刷新期间临时 false） |
| `rate_limited_at` + `rate_limit_reset_at` | 429 冷却（截图/上游限流） |
| `overload_until` | 529 过载冷却（默认 10 min，可配） |
| `temp_unschedulable_until` + `_reason` | 临时不可调度（规则命中） |
| `session_window_start/end/status` | Claude 会话窗口（5h 窗口） |
| `expires_at` + `auto_pause_on_expired` | 订阅到期 |
| `error_message` | 最近错误文本 |
| `last_used_at` | 最后调度时间 |
`scheduled_test_plans` 表可对账号配置定时测试计划（`scheduled_test_results` 存结果）。

---

## 8. 账户凭据格式

### 8.1 存储形态
`accounts.credentials` 为 **JSONB 明文**（无应用层加密！`001_init.sql:64` 注释写"加密存储"但代码未实现；`schema/account.go:79` 直接 `field.JSON`）。同理 `proxies.password`、`settings` 表中的 SMTP 密码等亦为明文（仅 `channel_monitors.api_key_encrypted` 明确 AES-256-GCM）。**管理 API 默认脱敏返回**，但 `GET /admin/accounts/data`（step-up 2FA）返回原文。

敏感键清单（`service/account_credentials_redact.go:5`）：
```go
"access_token","refresh_token","id_token","agent_private_key",
"api_key","session_key","cookie",
"password","sso_token","sso","sso-rw","clearTextPassword",
"aws_secret_access_key","aws_session_token",
"service_account_json","service_account","private_key"
```
脱敏规则：响应中删除敏感键，改以 `credentials_status: {"has_access_token":true,...}` 暴露存在性（`dto/credentials_redact.go`）。PUT 更新时 `MergePreservingSensitiveCreds` 保证未提交的敏感键不被清空。

### 8.2 各平台凭据结构（`platform` + `type` 决定）
| platform | type | credentials 关键字段 |
|---|---|---|
| anthropic | oauth | `access_token, refresh_token, expires_at, id_token?, agent_private_key?, model_mapping{}, header_overrides{}, extra: window_cost_limit/max_sessions/base_rpm/...` |
| anthropic | setup-token | `setup_token`/`access_token`（inference-only）、`model_mapping` |
| anthropic | apikey | `api_key`（可含 `base_url`） |
| openai | oauth | `access_token, refresh_token, id_token?, chatgpt_account_id, codex_*`（安装 ID/会话指纹）、`model_mapping` |
| openai | apikey | `api_key`, `base_url?`, `organization?` |
| gemini | oauth / apikey / service_account | `access_token/refresh_token`、`api_key`、`service_account_json`、`project_id`、`tier_id` |
| antigravity | oauth | `access_token/refresh_token`、`model_mapping`、`mcp_*` |
| grok | oauth / sso | `access_token/refresh_token`、`sso/sso-rw`（web SSO cookie，仅导入期使用） |
| bedrock | bedrock | `auth_mode(sigv4|apikey)`、`aws_access_key_id/aws_secret_access_key/aws_session_token`、`region` |
| kimi/zhipu/deepseek/minimax/opencode_go/command_code/cline/typesafe | apikey/upstream | `api_key`、`base_url`、协议选择（`api_protocol`） |
| 任意 | — | `model_mapping: {"请求名":"上游名"}`、`header_overrides`、`extra{...}` |

### 8.3 导入/导出格式（`handler/admin/account_data.go`）— 检测工具可直接解析
`GET /api/v1/admin/accounts/data?ids=&include_proxies=true`（导出，需 step-up）→
```json
{
  "type": "sub2api-data",          // 兼容旧值 "sub2api-bundle"
  "version": 1,
  "exported_at": "2026-12-04T...",
  "skipped_shadows": 0,
  "proxies": [
    {"proxy_key":"http|1.2.3.4|8080|u|p","name":"...","protocol":"http","host":"1.2.3.4","port":8080,
     "username":"","password":"","status":"active","expires_at":1730000000,
     "fallback_mode":"none","backup_proxy_name":"","expiry_warn_days":7}
  ],
  "accounts": [
    {"name":"acc-1","notes":null,"platform":"anthropic","type":"oauth",
     "credentials":{"access_token":"sk-ant-oat01-...","refresh_token":"...","expires_at":"...","model_mapping":{}},
     "extra":{},"proxy_key":"http|1.2.3.4|8080|u|p","concurrency":3,"priority":50,
     "rate_multiplier":1.0,"expires_at":null,"auto_pause_on_expired":true}
  ]
}
```
导入：`POST /api/v1/admin/accounts/data`，body `{"data": <上述结构>, "skip_default_group_bind": false}` → `DataImportResult{proxy_created, proxy_reused, proxy_failed, account_created, account_failed, errors[]}`。`proxy_key` 为 `protocol|host|port|username|password` 组合键，跨实例按 name 反查备用代理。spark 影子账号被显式排除（不持凭据）。
另有专用导入：`POST /admin/accounts/import/codex-session`（Codex session JSON）、`POST /admin/accounts/sync/crs`（claude-relay-service）、`oai2sub2api` 类第三方转换器生成同构 JSON。

### 8.4 创建账号请求（`POST /admin/accounts`）关键字段
`{name, notes, platform, type, credentials{...}, extra{...}, proxy_id, concurrency, priority, rate_multiplier, status, schedulable, expires_at, auto_pause_on_expired, group_ids[]}` —— 批量 `POST /admin/accounts/batch`、批量改凭据 `POST /admin/accounts/batch-update-credentials`。

---

## 9. 日志与风控相关表（面向检测/审计）

| 关注点 | 表/字段 | 是否存正文 | 保留 |
|---|---|---|---|
| 每条请求的 token/费用 | `usage_logs`（**不存 prompt/response 正文**，仅 token+金额+模型链+UA+IP+耗时） | 否 | 无自动清理；管理员建 `usage_cleanup_tasks` 手删 |
| 错误请求（含重试） | `ops_error_logs`（`request_body JSONB`、`request_headers JSONB`、`request_body_truncated/bytes`） | **是（仅错误请求，入库时已脱敏/截断）** | 由 ops 清理策略 |
| 错误分类 | `error_phase/error_type/severity/status_code/error_owner/account_status/upstream_status_code/provider_error_*` | — | — |
| 管理面操作 | `audit_logs`（`request_body TEXT`、`credential_masked`） | 是（管理面 body） | `audit_log_retention_days` 默认 180 |
| 提示词审计 | `prompt_audit_jobs.events`：`prompt_hash`、**`redacted_preview`**（脱敏预览，非全文）；完整 prompt 存 Redis `sub2api:prompt_audit:payload:<id>` TTL 短暂 | 部分 | 可批量删除 API |
| 内容风控 | `content_moderation_logs`（matched_keyword 等） | 否（命中摘要） | — |
| 渠道监控 | `channel_monitor_histories`（message ≤500B、quota JSONB） | 否 | 30 天 |
| 实时并发/流量 | `ops_system_metrics`、`ops_metrics_hourly/daily`、`ops_ingress_reject_aggregates`、`ops_job_heartbeats` | 否 | — |
| 计费幂等 | `usage_billing_dedup`（request_id + fingerprint） | — | 定期归档 |
| 用量聚合（快查） | `usage_dashboard_hourly/daily`、`usage_dashboard_hourly_users/daily_users`、`usage_group_daily_rollups` + watermark 表 | 否 | — |

**供审计复算的最小字段集**：`usage_logs.{request_id, requested_model, model, upstream_model, upstream_response_model, upstream_model_mismatch, account_id, api_key_id, user_id, group_id, billing_mode, input_tokens, output_tokens, cache_creation_*_tokens, cache_read_tokens, input_cost..cache_read_cost, total_cost, actual_cost, rate_multiplier, account_rate_multiplier, service_tier, reasoning_effort, long_context_billing_applied, cache_ttl_overridden, created_at}`。

---

## 10. 同机自动发现方案（可直接实现）

### 10.1 发现顺序（建议实现为探测链）
```
Step 1 端口探测：8080, 8081, 8088, 8000, 3000, 5432, 6379, 18080（TCP connect, 超时 300ms）
Step 2 HTTP 指纹：
        GET http://<ip>:<port>/health            → {"status":"ok"}
        GET http://<ip>:<port>/setup/status      → {"code":0,"data":{"needs_setup":false,...}}
        GET http://<ip>:<port>/api/v1/settings/public → 含 payment_enabled / registration_enabled 等
        GET http://<ip>:<port>/                    → HTML 含 sub2api 前端资源（嵌入前端）
        GET http://<ip>:<port>/v1/models（无 key）→ 401 且 body 为 Anthropic 或 OpenAI 错误格式
        三者中 ≥2 命中即判定为 sub2api 实例
Step 3 容器/进程/文件系统（同机）：
        docker ps --filter name=sub2api --format '{{.Names}}|{{.Image}}|{{.Ports}}'
        docker volume ls | grep -E 'sub2api|postgres'
        docker inspect sub2api-postgres --format '{{json .Mounts}}'
        查找 config.yaml: /app/data/config.yaml, /opt/sub2api/data/config.yaml,
                        /etc/sub2api/config.yaml, $DATA_DIR/config.yaml, ./config.yaml
        读取 config.yaml 的 database/redis 段得到真实 DB 坐标
        进程兜底: ps -ef | grep -E 'sub2api|weishaw' ; systemctl show sub2api
```

### 10.2 数据库接入（只读）
```bash
# 优先读 config.yaml 的 database 段；否则按默认值尝试
PGPASSWORD=<pwd> psql -h <host> -p 5432 -U <user> -d sub2api -c "\dt" | grep -q usage_logs && echo "sub2api DB"
# 只读账号建议：
CREATE ROLE checker_ro LOGIN PASSWORD '...';
GRANT CONNECT ON DATABASE sub2api TO checker_ro;
GRANT USAGE ON SCHEMA public TO checker_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO checker_ro;   -- 或仅 grants 下列视图
```
**推荐：在 DB 里建只读视图，避免触碰敏感列**（accounts.credentials / proxies.password / settings 敏感项）：
```sql
CREATE VIEW checker_accounts AS
SELECT id, name, platform, type, status, schedulable, priority, concurrency,
       rate_multiplier, proxy_id, last_used_at, expires_at,
       rate_limited_at, rate_limit_reset_at, overload_until,
       temp_unschedulable_until, temp_unschedulable_reason,
       session_window_start, session_window_end, session_window_status,
       error_message, created_at, updated_at
FROM accounts WHERE deleted_at IS NULL;

CREATE VIEW checker_channels AS
SELECT c.id, c.name, c.status, g.id AS group_id, g.name AS group_name,
       g.platform, g.rate_multiplier, g.model_pricing, g.model_routing
FROM channels c JOIN channel_groups cg ON cg.channel_id=c.id
JOIN groups g ON g.id=cg.group_id WHERE g.deleted_at IS NULL;

CREATE VIEW checker_usage AS
SELECT id, request_id, user_id, api_key_id, account_id, group_id, subscription_id,
       model, requested_model, upstream_model, upstream_response_model, upstream_model_mismatch,
       input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens,
       cache_creation_5m_tokens, cache_creation_1h_tokens,
       input_cost, output_cost, cache_creation_cost, cache_read_cost,
       total_cost, actual_cost, rate_multiplier, account_rate_multiplier,
       billing_mode, billing_type, request_type, stream, service_tier, reasoning_effort,
       long_context_billing_applied, cache_ttl_overridden,
       duration_ms, first_token_ms, ip_address, user_agent, created_at
FROM usage_logs;                     -- 视需要加 WHERE created_at >= now()-interval '30 day'

CREATE VIEW checker_apikeys AS
SELECT id, user_id, name, group_id, status, quota, quota_used, expires_at,
       rate_limit_5h, rate_limit_1d, rate_limit_7d, usage_5h, usage_1d, usage_7d,
       last_used_at, created_at
FROM api_keys WHERE deleted_at IS NULL;   -- 有意排除 key 列（凭据）
```
**核心查询**：
```sql
-- 最近 24h 各模型 token/费用汇总
SELECT model, requested_model, upstream_model,
       SUM(input_tokens) in_t, SUM(output_tokens) out_t,
       SUM(cache_read_tokens) cr_t, SUM(cache_creation_tokens) cw_t,
       SUM(total_cost) total_usd, SUM(actual_cost) actual_usd
FROM usage_logs WHERE created_at >= now() - interval '24 hours'
GROUP BY 1,2,3 ORDER BY actual_usd DESC;

-- "应扣 vs 实扣"复核（分组倍率异常检测）
SELECT date_trunc('hour', created_at) h, model,
       SUM(total_cost) raw, SUM(actual_cost) charged,
       SUM(actual_cost)/NULLIF(SUM(total_cost),0) AS effective_multiplier,
       AVG(rate_multiplier) avg_group_mult
FROM usage_logs WHERE created_at >= now() - interval '7 days'
GROUP BY 1,2 HAVING SUM(total_cost) > 0 ORDER BY 1 DESC;

-- 模型映射分叉（计费模型 ≠ 上游模型）
SELECT requested_model, model, upstream_model, upstream_response_model, count(*)
FROM usage_logs WHERE upstream_model_mismatch IS TRUE
  AND created_at >= now() - interval '24 hours' GROUP BY 1,2,3,4 ORDER BY 5 DESC;
```
**PostgreSQL 端口**：compose 默认不暴露；同机容器外访问需 `docker exec sub2api-postgres psql -U sub2api -d sub2api` 或临时加 `ports: ["127.0.0.1:5433:5432"]`（compose 注释给出）。

### 10.3 管理 API 接入路径（推荐主路径）
1. `POST /api/v1/auth/login {"email","password"}` → `data.access_token`（JWT）；若有 2FA → `POST /api/v1/auth/login/2fa`。
2. 依次尝试（首个成功即用）：
   - `x-api-key: admin-<64hex>`（若管理员曾轮换过 legacy key；可由配置/运维获得）
   - `x-api-key: adm_sc_...`（scoped key）
   - `Authorization: Bearer <jwt>`（管理员账号）
3. 关键读取端点：
```
GET /api/v1/admin/accounts?page=1&page_size=100&platform=&status=&lite=true
GET /api/v1/admin/groups/all
GET /api/v1/admin/channels
GET /api/v1/admin/channel-monitors
GET /api/v1/admin/usage?start_date=&end_date=&page=&page_size=100
GET /api/v1/admin/usage/stats
GET /api/v1/admin/dashboard/models
GET /api/v1/admin/accounts/:id/test          （连通性，SSE；注意会产生真实上游调用）
GET /api/v1/admin/system/version
GET /api/v1/admin/ops/account-availability
```
4. **只读优先**：绝不调用 `POST /admin/accounts/data`（导出明文凭据）、`/admin/backups/*`、`/admin/plugins/*`、`/admin/settings` PUT。若必需凭据清单，走 DB 视图（§10.2）。

### 10.4 Redis（可选，用于健康与实时态）
`apikey:auth:<hash>`（鉴权缓存）、`apikey:ratelimit:` / `apikey:rate:`、`concurrency:api_key:<id>`（并发槽 zset）、`leader:lock:*`、`image_task:*`、`sub2api:plugin-ui:v1:*`。Redis 默认不对外暴露；如可连，`KEYS concurrency:api_key:*` 可反映实时并发。

### 10.5 检测工具自身作为客户端（数据面）
- 直接用用户 API Key 调 `/v1/messages`、`/v1/chat/completions`；用 `GET /v1/sub2api/billing?include=group` 拿**该 Key 的生效倍率与高峰时段**（`gateway_key_billing.go:38`，响应含 `effective_rate_multiplier`、`group_rate_multiplier`、`user_rate_multiplier`、`peak_*`、`timezone`、`schema_version`）。
- `GET /v1/models` 列出分组/白名单/账号可用模型，是"模型路由"的权威视图。
- `GET /v1/usage` 拿该 Key 的日用量与模型统计（无需 admin）。

---

## 11. 对本检测项目的集成建议与风险

### 11.1 建议集成架构
```
[发现层] 端口+HTTP 指纹+Docker/文件系统 → 产出 instance{base_url, config_path, db_dsn}
[配置层] 解析 config.yaml（database/redis/server/run_mode/pricing.data_dir）
[数据层] 只读 DB 视图（checker_*）+ admin REST（只读端点）双通道互校
[探测层] 复用 sub2api 自身语义：
        - 轻量: GET /health, /v1/models(带 key), /v1/sub2api/billing
        - 账号级: POST /admin/accounts/:id/test（SSE；需评估是否允许触发上游调用）
        - 渠道级: POST /admin/channel-monitors/:id/run（自建 monitor，或读 history）
[审计层] usage_logs 复算 + ops_error_logs 错误归因 + audit_logs 管理操作追溯
[对账层] total_cost vs actual_cost vs groups.rate_multiplier vs user_group_rate_multipliers
```

### 11.2 高风险点（必须规避）
1. **凭据明文**：`accounts.credentials`、`proxies.password`、`settings` 中的 SMTP/支付密钥均为明文；`GET /admin/accounts/data` 会输出全部 OAuth token。检测工具必须默认不导出、不落盘、不日志。
2. **触发真实上游调用**：`POST /admin/accounts/:id/test`、`channel-monitors/:id/run`、`/admin/usage/cleanup-tasks`（删数据）均有副作用；`/admin/openai|gemini|grok/*` 会发起 OAuth 流程。默认只读。
3. **写操作面**：`/admin/accounts/data`(导入)、`/admin/settings`、`/admin/backups/:id/restore`、`/admin/plugins/*`、`/admin/system/{update,restart}` 会造成不可逆变更。
4. **step-up 2FA**：导出、备份、插件、部分代理操作要求 step-up；集成时需要预先 `POST /api/v1/user/totp/step-up`（需 TOTP）。
5. **simple 模式误导计费**：`RUN_MODE=simple` 时 `usage_logs` 仍写入（token/成本），但**不实际扣余额**；对账逻辑必须区分。
6. **倍率多层叠加**：`effective = group_rate × user_override × peak × service_tier × reasoning × long_ctx × deepseek_peak`；单看 `groups.rate_multiplier` 会误判"多收"。以 `usage_logs.rate_multiplier`（快照列）为准。
7. **价格表会变**：目录 24h 自动更新 + 哈希检查；同一请求在不同时刻复算可能不等。审计应使用 `usage_logs` 的金额快照列，而非重算。
8. **分区/清理**：`usage_logs` 可被管理员清理任务或分区策略删除（`usage_cleanup_tasks`），历史连续性不保证；`035_usage_logs_partitioning.sql` 表明可能按分区管理。
9. **迁移 checksum**：直接改库不会被工具链阻止，但应用启动会校验 `schema_migrations.checksum`；检测工具不要写任何迁移记录。
10. **Redis 依赖**：Redis 不可用时认证/限流 fail-close（`RateLimitFailClose`），管理 API 可能返回 500；探测需容忍。
11. **默认密码风险**：`.env.example` 中 `POSTGRES_PASSWORD=change_this_secure_password`；若运维未改，DB 可被同机任意进程直连——这既是自动化机会也是安全告警项。
12. **无默认管理员凭据**：AUTO_SETUP 下邮箱/密码随机生成且只打印一次；不存在"admin/admin"这类可猜凭据。集成应走配置文件/env（`ADMIN_EMAIL/ADMIN_PASSWORD`）或运维提供的密钥。

### 11.3 建议的"最小侵入"集成清单
- 只读 DB 连接（视图 + 独立只读角色），轮询 `usage_logs`（增量按 `id > last_id`，`created_at` 索引可用）。
- admin REST 只读端点（accounts/groups/channels/usage/stats/monitors）。
- 数据面：用被授权 Key 调 `/v1/sub2api/billing` + `/v1/models` + `/v1/usage` 做端到端校验。
- 健康：`/health` + `/setup/status` + `pg_isready` + `redis-cli ping`。
- 一切写操作（test/run/import/cleanup）默认关闭，仅在用户显式授权后启用，并记录审计。

### 11.4 关键代码引用索引（便于后续精确复核）
| 主题 | 位置 |
|---|---|
| 配置默认值 | `backend/internal/config/config.go:2100-2500` |
| 数据目录/配置文件路径 | `backend/internal/setup/setup.go:47,69` |
| 自动安装 + 管理员创建 | `backend/internal/setup/setup.go:593,646,398,487` |
| 管理鉴权中间件 | `backend/internal/server/middleware/admin_auth.go:29-165` |
| 管理路由全表 | `backend/internal/server/routes/admin.go:14-911` |
| 登录/会话路由 | `backend/internal/server/routes/auth.go` |
| 数据面路由 | `backend/internal/server/routes/gateway.go:199-548` |
| API Key 鉴权 | `backend/internal/server/middleware/api_key_auth.go` |
| 错误格式 | `backend/internal/server/middleware/middleware.go:83-140` |
| 计费核心 | `backend/internal/service/billing_service.go:1717-2060` |
| 倍率解析 | `backend/internal/service/gateway_usage_billing.go:907-935` |
| 扣费命令/幂等 | `backend/internal/service/usage_billing.go`、`gateway_usage_billing.go:290-400` |
| 缓存 token 归一化 | `backend/internal/service/gateway_forward_as_responses.go:333-370` |
| 凭据敏感键 | `backend/internal/service/account_credentials_redact.go` |
| 账号导入导出格式 | `backend/internal/handler/admin/account_data.go` |
| 账号测试 SSE | `backend/internal/handler/admin/account_handler.go:1299` + `service/account_test_service.go:364` |
| 渠道监控常量/探针 | `backend/internal/service/channel_monitor_const.go`、`channel_monitor_checker.go:185-260,407` |
| 迁移 runner | `backend/internal/repository/migrations_runner.go` |
| 价格表结构 | `backend/internal/service/pricing_service.go:263`、`backend/resources/model-pricing/*.json` |
| usage_logs schema | `backend/ent/schema/usage_log.go` + `backend/migrations/001,003,005,009,028,...,250` |
| channels schema | `backend/migrations/081_create_channels.sql` |
| ops_error_logs | `backend/migrations/033_ops_monitoring_vnext.sql:69` |
| prompt_audit | `backend/migrations/181_prompt_audit.sql` |
| audit_logs | `backend/migrations/180_audit_logs.sql` |

---
*报告生成：基于 commit 874e1b3 的静态阅读；未执行仓库任何代码。*

---

## 附录：对本地实机部署（sub2api-guokeai fork）的实测补充

本项目的适配器与检测项在 `D:\AI工作\sub2api-guokeai`（branch custom，基于上游 v0.2.27，
commit `1acbbc2`）的本地实机部署上做了验证，发现并处理了以下**上游文档未覆盖**的差异：

| # | 实测发现 | 影响 | 处理 |
|---|---|---|---|
| 1 | **管理面合规门**：`AdminComplianceGuard` 让 `/api/v1/admin/*`（**含只读**）在管理员确认合规承诺前统一返回 `423 ADMIN_COMPLIANCE_ACK_REQUIRED` | 适配器的 HTTP 管理通道整体不可用；若把 423 当登录失败会误报 | 登录改走 `/api/v1/auth/me` 认证；识别 423 并给出精确提示（本工具**不代为接受**合规承诺）；自动降级到 PG 只读通道 |
| 2 | **PostgreSQL 结构差异**：`accounts` 无 upstream 的 `provider/state/enabled/account_type/models/group_id`（改为 `platform/type/status/schedulable`，模型清单在 `extra`，分组经 `account_groups` 关联）；`usage_logs` 无 `status`，改有 `upstream_response_model`、`cache_creation_{5m,1h,30m,12h}_tokens`、`model_mapping_chain`、`billing_type` 等 65 列 | 硬编码列名的查询直接失败（实测返回 None → 静默降级） | 读取前先查 `information_schema.columns`，只 SELECT 实际存在的列并做别名映射；失败列降级为"缺失"而不是整条查询失败 |
| 3 | **数据面被余额门拦截**：余额为 0 时 `/v1/models`、`/v1/messages/count_tokens`、`/v1/chat/completions` 一律 403 `INSUFFICIENT_BALANCE` | 检测请求全部失败（应报告"面板拒绝"而不是"模型异常"） | 请求台账原样保留面板错误；各检测项按"无可判定数据"给出 inconclusive，并输出成功率类结论（实测 consistency=FAIL 0%） |
| 4 | **`/v1/sub2api/billing` 字段名不同**：返回 `effective_rate_multiplier` / `resolved_rate_multiplier` / `group_rate_multiplier` / `peak_rate_enabled`（峰时倍率定制），非上游的 `rate_multiplier` | 适配器取不到声明倍率 | 兼容读取多个字段；并新增子检测：**面板声明的生效倍率 vs 其日志记录的倍率**（>1.15× 判 CRITICAL，可发现峰时/分组隐形加成） |
| 5 | **失败请求不入 `usage_logs`**：失败（403 等）写进 `ops_error_logs`（`error_type/error_phase/error_source/error_owner/upstream_status_code`） | 原实现把 `usage_logs.status` 当失败标志（该列不存在） | 新增 `_pg_error_summary()` 读取 `ops_error_logs` 作为上游失败证据；`usage_logs` 只统计已计费用量 |
| 6 | **PG 只能读不能猜**：本机同时存在另一份 sub2api（`D:\Projects\sub2api`），配置里的 `server.port` 同为 8080 | 可能把**另一份部署的 DSN**挂到当前实例上（错误归属 → 计费审计失真） | 配置/数据库只做**候选**：优先用 Docker 容器的 bind mount 定位（本机实测 `D:\AI工作\sub2api-guokeai\deploy\data`），无 mount 时要求"唯一候选"，歧义则报告候选清单交人工选择 |
| 7 | **Docker 端口绑定形态**：`127.0.0.1:8080->8080`、`[::]:8080->8080` | 原实现只识别 `0.0.0.0:` → 找不到面板 | 通用解析 + 基础设施镜像（postgres/redis/mysql/…）排除 + 端口必须通过面板 HTTP 形态校验（容器名 `sub2api-postgres` 不再被误判为面板） |

> 结论：这类 fork 的**真实兼容点不在接口路径，而在 ①管理面门禁 ②数据库结构 ③字段命名 ④失败日志归属**。
> 本工具的"PG 只读 + schema 自适应 + 候选挂接"三条设计正好覆盖这些差异；检测侧在面板拒绝服务时
> 会如实给出"无法判定"，而不是编造结论。
