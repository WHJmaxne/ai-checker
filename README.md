# aichecker — AI 上游渠道自动检测

> 自动发现同机部署的 **new-api / one-api / sub2api** 面板，自动枚举渠道与账户，
> 对上游渠道做**指纹、智力、掺水、注入、token/缓存、计费**六大类检测，
> 输出可解释、可复现、可导出的证据链，并带 Web 界面。

![checks](https://img.shields.io/badge/checks-11-blue) ![tests](https://img.shields.io/badge/tests-57%20passed-green) ![python](https://img.shields.io/badge/python-3.10%2B-blue)

---

## 30 秒上手

```bash
python -m pip install -r requirements.txt
python run.py --scan            # 自动发现同机面板并启动界面
# → http://127.0.0.1:8787
```

```bash
# 无面板也能用：直接对任意 OpenAI/Anthropic 兼容端点检测
python -m aichecker.cli run --base-url http://127.0.0.1:3000 --key sk-xxx --model gpt-4o-mini
```

```bash
# 同机有面板：直接读账户里的上游地址+key 去检测上游（不建面板 Key）
python -m aichecker.cli upstreams --instance 1 --run --suite "fingerprint,iq,dilution,injection,token_audit"
```

## 它能查出什么

| 能力 | 方法（要点） | 实测 |
|---|---|---|
| **渠道自动发现** | 端口扫描 + HTTP 指纹（`/api/status`、`/health`、`/api/v1/auth/me` 401 包体）+ 同机 SQLite/`.env`/compose/Docker 扫描 + sub2api `config.yaml` | 命中 mock new-api（conf 0.85）✅ |
| **渠道/账户自动获取** | new-api（JWT/会话 + 渠道分页 + SQLite key），sub2api（`x-api-key`/JWT + `/admin/accounts` + PG `accounts.credentials`），DB 只读兜底 | 2 渠道入库 ✅ |
| **账户直连检测** | 直读账户里的 **`base_url` + 上游 key**，直接检测上游渠道——不需要面板 Key/余额/合规确认 | 实测 run `fail/D`：critical 隐藏 Prompt + token 虚增 21.9% ✅ |
| **指纹检测** | 41 条行为题库（身份正反向、特殊 token、能力地板、指令、语言、拒答、知识截止） | 身份矛盾被标记 ✅ |
| **默写/身份一致性** | 7 话术 × 多语言；**逐字相同 = 硬编码/伪造** | 硬编码被标记 ✅ |
| **智商检测** | 13 族 × 3 档运行时生成确定性题 + 19 条静态题；Wilson CI + SPRT；输出**实测档位** | 弱模型→FAIL ✅ |
| **掺水/替换检测** | 能力地板 + **分词器净指纹**（tiktoken 精确）+ 强制选择分布（JS 散度 vs 基线）+ 温度采样/缓存转录 + logprob 伪造 + 历史漂移 | 掺水→FAIL ✅ |
| **System Prompt 注入** | **输入 token 恒定偏移**（定量）、金丝雀系统提示、双系统互斥、用户内容逐字回显、提示词回读、品牌夹带 | 隐藏 380 token → CRITICAL ✅ |
| **token/缓存注入** | 输入/输出虚增（本地精确复算）、恒定隐藏开销差分、流式一致性、**全新随机前缀的缓存造假**、缓存写入/读取自相矛盾、低于门槛收缓存费 | 虚增 21.9% / 假缓存 → FAIL ✅ |
| **凭空高额扣费** | 面板日志**自证扣费**重建、应计费用对账、幽灵请求、失败仍计费、长上下文截断仍全量计费 | 3× 扣费 → CRITICAL ✅ |
| **协议/加密取证** | Anthropic thinking **签名**（不可伪造）、`inference_geo`、限流头动态递减、ID 前缀、跨厂商响应头 | 签名命中 ✅ |
| **推理链真实性** | reasoner→chat 降级检测（推理字段 + 陷阱题 + 难度-延迟相称性） | 降级被标记 ✅ |
| **一致性与稳定性** | 重复成功率、`max_tokens`/`stop`/JSON 模式遵从、流式完整性、`/v1/models` | 通过 ✅ |

## 项目结构

```
aichecker/
├── checks/       11 个检测项 + 判分器 + 统计工具 + 题目生成器 + 基线
├── probes/       双协议客户端（OpenAI/Anthropic、SSE、TTFT）、tiktoken 计数、题库加载
├── discovery/    端口/HTTP/文件/数据库/Docker/sub2api-config 发现
├── adapters/     new-api（JWT/渠道/日志/options 计费）、sub2api（x-api-key/PG/usage_logs）、通用
├── engine/       运行编排（预算/并发/超时/汇总）+ 定时调度
├── web/          FastAPI + 原生 SPA（无构建依赖）
└── banks/        指纹 / 档位 / 分布基线 / 静态智力题（YAML，可用户层覆盖）
tests/            57 项测试（含同机免凭据审计路径）+ 可模拟 9 种造假的 mock 上游
tools/demo_flow.py 全链路演示脚本
docs/             6 份第三方深度分析 + 实施方案 + 架构 + 13 份流程文档
```

## 文档索引

| 文档 | 内容 |
|---|---|
| [`docs/plans/00-总体实施方案.md`](docs/plans/00-总体实施方案.md) | 需求对齐表、检测矩阵、阶段计划、验收结果 |
| [`docs/plans/01-系统架构.md`](docs/plans/01-系统架构.md) | 模块依赖、关键接口、数据流、扩展点 |
| [`docs/flow/01-自动发现与同步.md`](docs/flow/01-自动发现与同步.md) | 三条发现通道、面板直读、适配器要点 |
| [`docs/flow/02-指纹检测.md`](docs/flow/02-指纹检测.md) | 题库 schema、判定逻辑、校准方法 |
| [`docs/flow/03-身份一致性.md`](docs/flow/03-身份一致性.md) | 7 话术、硬编码检测 |
| [`docs/flow/04-智力检测.md`](docs/flow/04-智力检测.md) | 生成器 13 族、档位判定、样本量依据 |
| [`docs/flow/05-掺水与替换检测.md`](docs/flow/05-掺水与替换检测.md) | 六路信号、基线采集、局限 |
| [`docs/flow/06-注入与篡改检测.md`](docs/flow/06-注入与篡改检测.md) | 六大探针与阈值 |
| [`docs/flow/07-token与缓存审计.md`](docs/flow/07-token与缓存审计.md) | 7 个子检测、随机前缀反证 |
| [`docs/flow/08-计费对账与幽灵扣费.md`](docs/flow/08-计费对账与幽灵扣费.md) | 日志自证、应计重建、失败计费 |
| [`docs/flow/09-协议取证·长上下文·推理链.md`](docs/flow/09-协议取证·长上下文·推理链.md) | 密码学级证据、三点针、推理链 |
| [`docs/flow/10-一致性与稳定性.md`](docs/flow/10-一致性与稳定性.md) | 参数遵从与流式完整性 |
| [`docs/flow/11-Web界面与API.md`](docs/flow/11-Web界面与API.md) | 页面与 31 条 API 路由、curl 示例 |
| [`docs/flow/12-测试与验证.md`](docs/flow/12-测试与验证.md) | 9 种 mock 造假模式与断言矩阵 |
| [`docs/flow/13-部署与运维.md`](docs/flow/13-部署与运维.md) | 同机部署、安全、成本、FAQ |
| [`docs/flow/14-账户直连检测.md`](docs/flow/14-账户直连检测.md) | 从面板账户直读 base_url+key 检测上游（无需面板 Key） |
| [`docs/analysis/00-汇总.md`](docs/analysis/00-汇总.md) | 6 份调研的采纳矩阵与许可说明 |
| `docs/analysis/01..06` | hlwy-ai-checker / lm-detector / sub2api / new-api / 账号管理工具 / 检测技术 深度分析 |

## 快速验证（含造假复现）

```bash
# 终端 A：起一个"带注入+虚增"的假中转（同时也是假面板）
python tests/mock_upstream.py --port 9099 --mode inject
# 终端 B：
python run.py --port 8787
# 终端 C：
python tools/demo_flow.py --server http://127.0.0.1:8787 --mock-port 9099
```

实测输出：`结论=fail 等级=D`，并给出
`critical 检测到隐藏 System Prompt（+380 token）`、`high 输入 token 虚增 21.9%`、
`high 系统提示词未生效`、`high 身份回答逐字相同` 等 7 条发现。

其他模式：`dilute 掺水 / inflate 虚增 / cache_fake 缓存造假 / identity_mismatch 身份不符 /
cached_answers 响应缓存 / truncate 静默截断 / chat_only 推理降级 / billing_inflate 计费虚高`。
全部 11 种模式（含 healthy 基线与 user_scope 面板保真模式）的断言由 `python -m pytest tests/ -q` 覆盖：57 passed。

## 配置要点（`config.yaml`，亦可在界面编辑）

```yaml
adapters:
  preference: db_first          # 只读数据库优先（默认）| api_first：接口优先、失败回落 DB
checks:
  iq:       {enabled: true, weight: 1.2}
  dilution: {enabled: true, weight: 1.5}
  injection:{enabled: true, weight: 1.4}
  token_audit: {enabled: true, weight: 1.3}
  billing:  {enabled: true, weight: 1.2}
thresholds:
  token_delta_tolerance: 0.12   # token 计数容差
  iq_ratio_warn: 0.85           # 掺水警告阈值
  iq_ratio_fail: 0.6
engine:
  max_requests_per_run: 400     # 成本硬上限
discovery:
  candidate_ports: [3000, 3001, 8080, 8000, 8081, ...]
```

## 安全与合规

* 面板数据库**只读**打开；对面板不做任何写操作；API 输出全程脱敏。
* 仅用于**你拥有或已获授权**的渠道；探针为普通 API 调用，会产生真实费用。
* 建议 `server.api_token` + 仅监听 `127.0.0.1`；凭据以本机明文存储，请限制 `data/` 权限。
* 第三方项目仅作方法参考，未复制代码；各自许可见 `docs/analysis/00-汇总.md` §4。
