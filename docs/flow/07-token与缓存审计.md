# 流程 07 — Token 与缓存审计

> 目标：不信任上游返回的 `usage`，用**客户端可验证的量**重建真实 token 数，并识别
> 输入虚增、输出虚增、恒定隐藏开销、流式不一致、缓存字段造假。
> 本文件对应"token 注入 / 缓存注入"这一需求。

## 1. 七个子检测（`checks/token_audit.py`）

| 子检测 | 方法 | 判定 |
|---|---|---|
| `prompt_inflation` | 400 个随机 hex 词（≈精确计数已知）→ 比较 `reported prompt_tokens / 本地精确值` | >1+12% 虚增(HIGH)；<1−12% 偏低(MEDIUM，可能是换家族分词器) |
| `completion_inflation` | 要求逐字输出 60 个随机词 → 用 tiktoken 重算返回文本 | >1+12% 虚增(HIGH) |
| `hidden_overhead` | 差分：`Δreported − Δlocal`（追加已知 150 词） | >80 → HIGH「每个请求恒定隐藏开销（≈+N token）」 |
| `stream_consistency` | 同一请求流式/非流式各一次，比较 `prompt_tokens` | 偏差 >max(12%,15%) → HIGH |
| `cache_unique_prefix` | 全新随机 500 词前缀（本地从未发送过）**不带 cache_control** | 报 `cached_tokens/cache_read>0` → **CRITICAL 缓存造假**；`cache_read > prompt_tokens` → CRITICAL（数据自相矛盾） |
| `cache_control_flow` | Anthropic：带 `cache_control` 的前缀连发两次 | 首写 0 次读 >0 → CRITICAL「未写入即命中」；写 >0 读 =0 → HIGH「只收写入费」 |
| `cache_subminimum` | 前缀 <1024 token 仍带 `cache_control` | 报 `cache_creation>0` → HIGH（低于官方缓存门槛却收费） |

## 2. 为什么"全新随机前缀"是不可反驳的证据

上游缓存的前提是**曾经见过该前缀**。本检测的这份前缀由本轮运行的随机数生成器现场产生，
在世界上首次出现，且我们**不请求缓存**（无 `cache_control`）：

```
如果上游仍报告 cached_tokens > 0  →  只可能是伪造/虚报（或从别处拿到的响应被标注为缓存）
```

这条判据不依赖任何基线，也不受"是否支持缓存"影响。

## 3. 计费含义（与 flow/08 联动）

| 现象 | 计费影响 | 联动证据 |
|---|---|---|
| 输入虚增 21.9%（实测 demo） | 每次请求多付约 1/5 的输入费用 | `billing` 的应计费用重建；`logs.other.model_ratio` |
| 恒定隐藏开销 +380 | 每个请求都为不可见内容付费 | `injection.prompt_offset`（同一实测） |
| 假的 `cached_tokens` | 通常账单把缓存按折扣计费 → 面板可"按折扣计费但向上游按全价、或反之"做差 | `billing`：用 `cache_ratio` 重建应计费用 |
| 流式与非流式不一致 | 某些面板对流式少算/多算 | `billing` 的 `logs.quota` 对照 |

## 4. 配置

```yaml
checks:
  token_audit:
    enabled: true
    weight: 1.3
    prompt_samples: 3          # 输入计数采样次数（取比值均值）
    overhead_tokens_threshold: 80
thresholds:
  token_delta_tolerance: 0.12  # 统一容差
```

## 5. 输出

* `metrics.prompt_tokens`：每个样本的 `local_tokens / local_method / reported / ratio / delta`
* `metrics.completion_tokens / hidden_overhead / stream_consistency / cache.*`
* `metrics.signals`：7 个子信号的 good/warn/bad/unknown
* findings：虚增/隐藏开销/缓存造假分别成条，含具体数字与样本

## 6. 验证

| 测试 | 期望 |
|---|---|
| `test_inflate_mode_fails_token_audit` | token_audit=FAIL；finding 含"虚增"；`prompt_tokens.avg_ratio > 1.1` |
| `test_cache_fake_mode_is_detected` | token_audit=FAIL；finding 含"缓存"（全新前缀被报命中） |
| `test_healthy_run_is_clean_on_accounting_and_injection` | token_audit ∈ {pass, warn}，无"虚增"类 finding |
| 单元：`test_exact_counting_for_openai_family` | tiktoken 路径可用（method=exact） |

## 7. 局限与说明
* **非 OpenAI 家族**无精确分词器 → `completion_inflation` 不给结论，`prompt_inflation` 用启发式估计
  （`estimate_tokens`，CJK 1.05 token/字、拉丁 3.9 字符/token），并在 metrics 中标注 `local_method=estimate`。
* **合法缓存**：真实 OpenAI 自动缓存会在重复前缀上报 cached_tokens —— 我们的前缀是不可重复的，
  所以不会误伤；`cache_control_flow` 的两次请求是"合法的缓存使用流程"，只有自相矛盾（未写即读、
  读了不写）才判失败。
* 若上游完全不返回 `usage` → 所有子检测 unknown → 整体 INCONCLUSIVE，并在报告中提示
  "该渠道无法审计计费"（这本身就是重要信息）。
