# aichecker — AI 接口检测台

对你拥有或已获授权的 AI 上游接口做检测，报告优先展示**明确数值和一句话结论**，不再逐层展示原始证据字段。

## 默认报告

默认运行**核心 5 项**：`fingerprint,injection,token_audit,cache,iq`（指纹、提示与 system prompt 注入、token 注入、缓存注入、基础能力），请求上限 80 次。

其余检测项（身份、掺水、一致性、协议取证、上下文完整性、工具、联网、知识、分档膨胀、思考、厂商专项、视觉、鹈鹕骑自行车）仍可从「进阶自定义检测」或 `full` 预设选用；不适用的专用检查会标记跳过。

| 指标 | 展示方式 | 含义 |
|---|---|---|
| 行为指纹匹配率 | 例如 `100%` | 有效行为样本中符合预期的比例；不是精确型号真伪概率 |
| 注入量估算 | 例如 `≈380 token` | 多档输入计量拟合出的固定附加量，可能包含协议封装和隐藏上下文 |
| 输入 / 输出膨胀 | 例如 `+50%` | 上游报告用量相对本地计数的增幅，分别列出输入、输出；计数为估算时明确标注 |
| 缓存注入率 | 正常为 `0%` | 可核验的超额缓存读取 / 同批有效轮次完整输入；正常命中和写入不计为注入，缺证据不填 0 |
| 能力表现 | 例如 `92/100` | 九道生成式推理题的本次答题表现；显示正确、部分得分和缺项，不单独代表模型等级 |
| 参考报告 | Chanshui 兼容字段 | `GET /api/runs/{id}/chanshui` 保留总分与分项分值；旧版 `/api/runs/{id}` 继续提供脱分、脱敏报告 |

缓存注入率不是缓存命中率。OpenAI 的输入总量已含缓存部分；Anthropic 的完整输入需将非缓存输入、缓存读取和缓存创建相加。检测以仍保留在串行对话中的历次已发送完整输入及实际保留的回复作为可复用前缀的保守上界，不因上一轮上报的输入量下降而丢弃更早的前缀，并以当前完整输入封顶。仅将超界读取计入分子；首轮公共前缀及重试后命中单独处理。`0%` 仅表示本次未观察到超额读取，不证明服务商内部缓存、分词总量或实际扣费。兼容 OpenAI `prompt_tokens_details.cached_tokens` 和 DeepSeek `prompt_cache_hit_tokens`，字段缺失不补成 0。整批轮次不完整时不输出百分比；若部分可核验轮次确有超额读取，单独显示超额 token 数及“整体注入率无法计算”。历史报告按保留证据重算当前判定，已失效的旧异常保留为更正记录，不改写原始检测数据，也不补造过去缺失的字段。

三种非通过状态含义不同，不要混看：

- **未完成（error）**：上游没有返回可用响应（5xx、超时、鉴权失败、预算耗尽），本项没有结论；运行结论会写明具体原因。
- **证据不足（inconclusive）**：上游有响应但缺少可判定字段（如未返回 usage / reasoning_tokens / 缓存计数）。
- **检测到差异 / 发现异常（warn / fail）**：拿到了证据并完成判定。

没有有效数据时显示“未测/无法估算”，不会将失败请求伪装成 0 注入或 100% 通过。能力分数不用于单独断言换模型。需要排查时可导出脱敏 JSON，页面只保留简短中文明细。

“隐藏计费”（`billing`）独立检测已移除；旧配置、旧调度中的该项不再执行，历史页面和报告不再展示其判定，原始数据库记录保留。token 用量审计与面板日志等共享能力不受影响。

## 鹈鹕骑自行车（可选高级检测）

在「进阶自定义检测」勾选“鹈鹕骑自行车”，或通过 `--suite pelican` 运行。核心和巡检默认不包含该项，全量预设包含。固定提示词为：

> 请生成可直接运行的单文件HTML，使用内联SVG绘制鹈鹕骑自行车的二维循环动画。画面以鹈鹕和自行车为主体，展示清晰的身体结构、踩踏动作和车轮转动，配合协调的背景、配色与层次。动画应流畅自然、衔接连续，并适配不同屏幕尺寸。禁止依赖外部资源，只输出完整HTML，不要代码围栏或解释文字。

仅自动验证生成是否完整、HTML/内联 SVG 结构、代码围栏及静态可识别的外部依赖；不会给造型、动作、美观度打分或将结果纳入渠道评分。默认流式输出预算为 16384 tokens，可用 `checks.pelican.max_tokens` 调整（1024–32768）。完整原始回答独立保存，上限为 1 MiB，截断、空响应与生成未完成会明确标记。

运行详情支持按需查看源码、下载 HTML 和隔离预览。预览禁用脚本、外部资源、表单与跳转；CSS/SVG 动画可以播放，依赖 JavaScript 的作品需下载后自行审查。下载内容是模型生成的未受信任代码，请先检查，不要用带有敏感会话的浏览器直接运行。

## 按目标查看历史

点击目标列表的“历史记录”，或在运行记录页选择检测目标。筛选按目标 ID 区分，即使地址、模型相同也不会合并；分页、刷新和从详情返回都保留所选目标。删除目标不会删除历史，仍可通过运行列表中的目标 ID 查看。

## 重试与上游看门狗

- 瞬时故障（5xx、429、超时、网络抖动）每个探针默认重试 2 次，指数退避并遵守 `Retry-After`；每次尝试都会写进证据账本并计入请求预算。
- 连续 6 个「探针」不可用（或 3 次鉴权失败）才触发看门狗——一个探针重试多次只算 1 次失败，短暂抖动不会因为重试次数把看门狗顶穿。触发后先发恢复探针确认（默认 2 次，5s/10s 退避）：**上游已恢复则本次运行继续跑完**，仍不可用才提前结束、在运行结论里写明原因并把剩余检测项标记「未执行」。
- 恢复次数与恢复探针总量都有上限（`upstream_max_recoveries`，整轮最多 8 个探针），真故障不会把预算花在反复试探上；凭据被拒（401/403）不做恢复探测。
- 出口代理（`HTTP(S)_PROXY`）如果整体拒绝建连（例如 Clash/v2ray 挂掉时报 `SSL: UNEXPECTED_EOF_WHILE_READING`），或持续返回网关错误（502/503/504）而直连可达，会**自动绕过代理并沿用直连跑完本轮**，运行记录里标注 `proxy_fallback_used`；直连同样不可用时按冷却时间停止再试，置 `engine.proxy_fallback_direct: false` 可强制走代理。
- 可用 `engine.retries`、`engine.retry_backoff_s`、`engine.abort_after_upstream_failures`、`engine.abort_after_auth_failures`、`engine.upstream_recovery_attempts`、`engine.upstream_recovery_wait_s` 调整；`retries: 0` 表示不重试，`upstream_recovery_attempts: 0` 表示关闭恢复探测、触发即终止。

## 快速开始

```bash
python -m pip install -e ".[dev,tokens]"
python run.py
# http://127.0.0.1:8787
```

创建目标：填写地址、模型和 API Key，点击核心检测（也可在弹窗里切换到「计费巡检」3 项或「全量检测」20 项）。家族、旧扩展检查档位和请求头放在高级设置。

```bash
# 一次性运行默认 5 项；使用环境变量避免把密钥放进命令行参数
export AICHECKER_API_KEY='sk-xxx'
python -m aichecker.cli run --base-url https://api.example.com/v1 --model gpt-4o-mini --json
# 按需选择扩展项目
python -m aichecker.cli run --base-url https://api.example.com/v1 --model gpt-4o-mini --suite injection,token_audit,context_integrity --max-requests 120
```

CLI 单次运行默认用临时数据库，结束后删除；只有显式传 `--save-target` 才把目标和密钥保存在本地数据库。探测会产生真实上游请求及费用。

## 实例自动发现

支持同机 **new-api、one-api、sub2api**。默认扫描配置中的候选端口，结合公开 HTTP 指纹和可读的本地数据库/配置识别。仅返回普通 HTML 的 200 响应不会被认作 new-api；回环及私网地址的 HTTP 指纹请求不经过出网代理。

Docker 在 Linux/WSL 使用 `network_mode: host`，才可直接探测宿主机的 `127.0.0.1:3000/3001/8080`。桥接网络需将 `discovery.scan_hosts` 配置为可达宿主机地址，容器内 localhost 不等于宿主机。

```bash
python run.py --scan
python -m aichecker.cli scan --json
```

自动发现只访问面板公开接口；账户同步和只读数据库读取沿用原有配置。目标新增、编辑、删除、筛选、批量启停、定时检测和历史报告保留。

## API

- `GET /api/v1` 与 `GET /api/v1/openapi.json`：Chanshui 风格异步审计元数据和精简 OpenAPI。
- `GET /api/seal`：获取进程级 RSA-OAEP-256 + AES-256-GCM 请求封装公钥。
- `POST /api/v1/audits`：提交审计（支持参考加密 envelope 或 JSON；1 IP/分钟，提交后立即返回 202）。
- `GET /api/v1/audits/{id}`：轮询内存任务及 `probes` / `verdict` 报告；24 小时到期或服务重启即丢弃。
- `GET /api/checks`：检查目录与核心 5 项默认套件。
- `GET /api/presets`：预设（核心 5 项 / 计费巡检 3 项 / 快速旧版 / 全量 20 项）与请求预算。
- `POST /api/targets/{id}/run`：省略 `suite` 或传 `{"preset":"core"}` 使用默认检测，`{"preset":"cost-patrol"}` 只跑提示注入、token 审计和缓存三项。
- `GET /api/runs?target_id={id}&page=1&page_size=20`：按检测目标查询历史记录，先筛选再分页。
- `GET /api/runs/{id}`：现有脱分报告，每项含 `display` 数值卡片与 `summary.cards`。
- `GET /api/runs/{id}/chanshui`：将历史结果投影为 Chanshui 风格 `probes` / `verdict`，包括分项和归一化总分；`expires_at` 为 `null`，保留期限由本地存储策略决定。
- `POST /api/runs/{id}/cancel`：取消并保留已完成结果。
- `GET /api/runs/{id}/export`：数值报告及脱敏诊断数据。
- `GET /api/runs/{id}/artifacts/{artifact_id}`：受 API 鉴权保护的原始 HTML 源码；不会进行会改写程序的报告脱敏。
- `GET /api/runs/{id}/artifacts/{artifact_id}/download`：下载原始 HTML 附件，不作为主站同源页面执行。

单次 `/api/v1/audits` 的审计数据写入独立临时数据库，完成后删除；只将脱敏结果留在进程内存 24 小时。目标地址必须解析到公网 IP，并将每次连接固定到已校验 IP，阻止 HTTP 重定向，减少 DNS rebinding 和本地/私网 SSRF 风险。加密 envelope 与 API Key 不能代替 HTTPS；API 计数器当前为进程内存计数，服务重启会清零。

## Docker 升级与验证

部署编排见 [deploy/docker-compose.yml](deploy/docker-compose.yml)，面板示例见 [deploy/panels/docker-compose.yml](deploy/panels/docker-compose.yml)。其中本机代理地址和端口需按实际环境调整；包含凭据的本地部署记录不随源码分发。

```bash
# WSL 内，从项目根目录运行
# 先备份，BACKUP 必须是尚不存在的目录
BACKUP=/app/data/backups/upgrade-$(date +%Y%m%d-%H%M%S)
docker exec aichecker python tools/deployment_check.py --backup "$BACKUP"
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml up -d --no-build
# 将路径换成上一步实际返回的 manifest
docker exec aichecker python tools/deployment_check.py --verify "$BACKUP/manifest.json" --scan --expect-numeric
```

首次升级旧镜像时它没有新验收脚本，可用 `docker exec -i aichecker python - --backup "$BACKUP" < tools/deployment_check.py`。备份包含 SQLite 一致性快照和配置，保存在本机 data 挂载中，勿公开。升级不删除数据卷，不改变目标启停或面板容器。镜像健康检查使用本机鉴权配置，不输出密钥。

## 测试与隔离预览

```bash
python -m pytest -q
node --check aichecker/web/static/app.js
python tools/ui_preview.py --port 8788 --mock-port 9099
# 多页样例（临时数据库，不发真实上游请求）
python tools/ui_preview.py --port 8788 --mock-port 9099 --pagination-fixtures 45
```

预览使用临时数据库和本地模拟上游，不读取真实配置；测试不替代真实模型指纹校准。注入探针覆盖直接覆盖、伪造角色、文档/工具文本模拟、编码、多轮、系统金丝雀、回显与推广夹带，以及 system prompt 专项（忠诚度探针 + 双随机系统提示下的泄露交叉比对，只把「两次相同且本端从未发送」的文本判为上游注入）；缓存注入项使用本轮随机共享前缀核验读取计量是否超出可复用范围，正常命中不算注入，公共前缀与重试不明的情况不直接判造假；工具检查只验证结构化调用与回合续接，不会执行外部工具；视觉项发送本地生成图表，不能代表所有图像格式和真实视觉任务。

本项目参考并兼容 [kiss-kedaya/chanshui](https://github.com/kiss-kedaya/chanshui) 的公开检查目录、探针行为与报告词汇；检测逻辑独立编写。数值指纹银行随 Chanshui 生成数据一并分发，其元数据来源为 `Ikaleio/lm-detector`；两者的 MIT 许可文本随包保存在 `THIRD_PARTY_LICENSES/`。指纹和厂商兼容探针均是统计/行为启发式，不能单独证明模型身份或接口官方性。

本实现对齐公开检测项、主要探针族、典型结果结构和计分权重，但不是逐字节/逐运行一致的 fork：IQ 使用 Python RNG 与独立措辞，题目生成/答案 judge 按源逻辑移植而非 Go 随机序列；视觉图表尺寸与 OHLC 任务对齐，但绘图字体/像素不保证一致；SSE 只保留有界、脱敏的结构化证据，不能复放原始线缆；Kimi 的部分流式工具 delta 与 `max_tokens`→`max_completion_tokens` fallback 尚未完整移植；OpenAPI 文档为精简子集，协议 auto 目前只在 Anthropic Messages 与 OpenAI Chat 间选择。公共审计计数是内存计数，重启会清零，不等同参考服务的持久 aggregate counter。真实目标曾因容量错误出现 IQ 空响应，故总分/答题表现需要在上游稳定时复测；上线前仍需做目标环境压力、反向代理/TLS、日志保密与长时任务监控验收。



## 安全

默认只监听回环地址；对外使用前配置 `server.api_token`、HTTPS 和访问控制。凭据在本机 SQLite/配置中保存，限制 data 和备份权限。导出有脱敏，但分享前仍应复核上游返回内容。`docs/` 中旧评分/无评分方案均为历史资料，以当前实现和本文为准。
