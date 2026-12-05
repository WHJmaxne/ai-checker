# 流程 11 — Web 界面与 REST API

> 目标：零构建依赖的单页界面 + 完整 REST API（可用 curl/脚本驱动），并保证凭据脱敏与证据可导出。

## 1. 启动

```bash
python run.py                      # http://127.0.0.1:8787
python run.py --scan               # 启动前先跑一次自动发现
python run.py --host 0.0.0.0 --port 9000
python -m aichecker.cli serve --port 8787
```

`config.server.api_token` 非空时，所有 `/api/*` 需要 `Authorization: Bearer <token>`
（或 `?token=`）；静态页面不受影响。

## 2. 页面结构（`web/static/`）

| 路由 | 页面 | 功能 |
|---|---|---|
| `#/dashboard` | 总览 | 实例/目标/运行/高危发现计数、最近运行表（含风险等级 A/B/C/D）、最近高危发现 |
| `#/discovery` | 实例发现 | 一键扫描（可加端口）、扫描报告（HTTP/文件/数据库/容器）、实例表：同步渠道、**账户直连检测**、批量建目标、协议诊断、删除 |
| `#/targets` | 检测目标 | 目标列表、新建/编辑（协议/声明家族/档位/附加头）、单目标运行（勾选检测项 + 请求/token 预算）、定时任务、批量运行全部 |
| `#/runs` `#/runs/{id}` | 运行记录 | 列表 + 详情：总体结论/等级/分数、进度条（运行中轮询）、每个检测项卡片（分数/置信度/摘要/全部 metrics 展开）、findings 表、**上游请求台账**（用途/模型/HTTP/报告 tokens/本地计数/延迟/摘要）、JSON 导出 |
| `#/banks` | 题库 | 各题库条数与分类、查看/编辑（JSON 视图，保存到用户层）、校验 |
| `#/settings` | 设置 | 检测项启用与权重表、完整 config 编辑（JSON），保存即写入 `config.yaml` |

## 3. REST API（`web/app.py`）

### 3.1 元信息
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 版本与时间 |
| GET | `/api/checks` | 11 个检测项（id/title/category/description/enabled/weight）+ 默认套件 |
| GET | `/api/config` | 脱敏后的配置（`api_token`/`api_key` 显示为 `<set>`） |
| PUT | `/api/config` | 深合并保存 |

### 3.2 发现与实例
| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/discovery/scan` | `{extra_ports:[9099]}` → 三通道扫描报告 |
| GET | `/api/instances` | 实例列表（含 channel_count；meta 中凭据显示 `<set>`） |
| DELETE | `/api/instances/{id}` | 删除实例及其渠道 |
| POST | `/api/instances/{id}/sync` | `{username,password,access_token,admin_key}` → 登录 + 导入渠道 |
| GET | `/api/instances/{id}/channels` | 已导入渠道/账户 |
| POST | `/api/instances/{id}/adapter_call` | 诊断：`{action:"logs"|"pricing"|"balance"|"test_channel"|"channel_models"|"create_token"}` |
| GET | `/api/instances/{id}/accounts` | 面板账户池（凭据**打码** + `probeable` 标记是否可直连检测） |
| POST | `/api/instances/{id}/accounts` | 同上，但允许在 body 里临时提供面板凭据：`{admin_key \| username+password \| access_token}` |
| POST | `/api/instances/{id}/accounts_targets` | **账户直连检测**：读账户里的 base_url+key，直接对上游建目标（`{model?,limit?,run?,suite?}`） |

### 3.3 目标与运行
| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/targets` | 列表 / 新建（`api_key` 仅入不出） |
| PATCH/DELETE | `/api/targets/{id}` | 更新 / 删除 |
| POST | `/api/targets/bulk_from_instance` | 按渠道×模型批量建目标 |
| POST | `/api/targets/{id}/run` | `{suite:[...], overrides:{max_requests,max_tokens}, adapter:{...}}` → `{run_id}` |
| POST | `/api/targets/{id}/capture_baseline` | 采集分布基线写入题库用户层 |
| GET | `/api/runs` `?limit=&target_id=` | 运行列表（含 risk_grade） |
| GET | `/api/runs/{id}` | 运行详情：run/target/results/findings/probes/progress |
| GET | `/api/runs/{id}/progress` | 轻量轮询（status/progress/current） |
| POST | `/api/runs/{id}/cancel` | 取消 |
| GET | `/api/runs/{id}/export` | 完整 JSON 证据包（run+results+findings+probes） |

### 3.4 其他
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/findings?limit=&severity=&run_id=` | 发现汇总 |
| GET | `/api/profiles` | 历史基线（漂移检测数据） |
| GET | `/api/banks` / `/api/banks/{name}` | 题库摘要 / 内容 |
| PUT | `/api/banks/{name}` | 保存用户层题库 |
| GET/POST/DELETE | `/api/schedules` | 定时检测任务 |

## 4. 安全与脱敏

| 位置 | 处理 |
|---|---|
| `targets.api_key` | 出参替换为 `api_key_masked` + `has_api_key`，永不回传明文 |
| `instances.meta.{username,password,access_token,admin_key}` | 出参显示 `<set>` |
| `config.server.api_token`、`judge.api_key` | `<set>` |
| `probe_records.payload` | 请求体经 `_redact()`（截断长文本、剔除敏感头） |
| 面板数据库 | 只读打开（`mode=ro`），凭据列不选/不落库 |

## 5. 用 curl 驱动完整流程（可脚本化）

```bash
# 1) 发现
curl -s -X POST localhost:8787/api/discovery/scan -H 'Content-Type: application/json' \
     -d '{"extra_ports":[9099]}' | jq '.instances[] | {kind,base_url,confidence}'

# 2) 同步渠道（new-api 管理员）
curl -s -X POST localhost:8787/api/instances/1/sync -H 'Content-Type: application/json' \
     -d '{"username":"root","password":"123456"}' | jq '.imported'

# 2b) sub2api（管理员密钥）
curl -s -X POST localhost:8787/api/instances/2/sync -H 'Content-Type: application/json' \
     -d '{"admin_key":"admin-<64hex>"}' | jq '.channels[:3]'

# 3) 建目标并运行
curl -s -X POST localhost:8787/api/targets/bulk_from_instance -H 'Content-Type: application/json' \
     -d '{"instance_id":1,"base_url":"http://127.0.0.1:3000","api_key":"sk-...","models":["gpt-4o-mini"]}' | jq
curl -s -X POST localhost:8787/api/targets/1/run -H 'Content-Type: application/json' \
     -d '{"suite":["iq","dilution","injection","token_audit","billing"]}' | jq

# 4) 取结果与导出
curl -s localhost:8787/api/runs/1 | jq '{status:.run.status, grade:.risk_grade, score:.run.summary.overall_score}'
curl -s localhost:8787/api/runs/1 | jq -r '.findings[] | "\(.severity) \(.title)"'
curl -s localhost:8787/api/runs/1/export > run_1.json
```

## 6. 风险等级映射

`engine/runner.py::risk_grade`：

| 等级 | 条件 |
|---|---|
| A | 全部通过且综合分 ≥90 |
| B | 通过（分数 <90）或 警告（分数 ≥70） |
| C | 警告（分数 <70） |
| D | 任一检测项 FAIL |
| 空 | 无结论（全部 inconclusive/error） |

## 7. 验证

| 冒烟项 | 结果 |
|---|---|
| `GET /api/health` | `{"ok":true,"version":"0.1.0",...}` |
| `GET /api/checks` | 11 个检测项 + 默认套件 11 项 |
| `GET /` / `/static/app.js` / `/static/style.css` | 200 |
| `GET /api/banks` | distribution/fingerprint/iq_static/tiers 四类 |
| `python tools/demo_flow.py` | 全流程经 Web API 跑通并输出 critical/high findings |

## 8. 前端实现说明
* 原生 JS（`app.js`，约 600 行）+ 一份 CSS；无框架、无构建、无 CDN。
* 路由：`location.hash`；表格/卡片由模板字符串渲染，所有插值经 `esc()` 转义（防注入）。
* 运行中页面每 2.5 s 轮询进度；结束后自动刷新详情。
* 所有破坏性操作（删除实例/目标/取消运行）走确认框。
