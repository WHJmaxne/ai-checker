# lm-detector 深度分析

> 分析对象：https://github.com/Ikaleio/lm-detector（LM Fingerprint Detector，`fpd` CLI + Web + 四语言 SDK）
> 本次读取的精确版本：**commit `e2d7592151c2d0002c5c942dba35400dcd950701`**（`Merge pull request #55 from MiaM1ku/enroll/minimax-m4`，提交时间 2026-12-04 03:49:27 +0800）
> 获取方式：`git clone --depth 1 --filter=blob:none --no-checkout` + cone sparse-checkout（排除 `data/collections` 2GB trace），代码与文档全量读出；大文件（`unified_bank.json` 18.6MB / `unified_reference.jsonl` 24.4MB / `shared_detector.bin` 6.7MB / `tokenizer_bank.json` 78KB / `enrollment-suite.json` 152KB）用 `git show` 流式取出后离线解析，未执行仓库内任何代码。
> 仓库实测规模（`git ls-tree -r` 统计）：16,605 个 blob，其中 `data/` 占 2,051MB / 16,246 文件（几乎全是 `data/collections/**` 原始 trace body），代码与文档合计约 20MB。
> 分析范围：`README*`、`AGENTS.md`、`docs/content/docs/**`（中英全文）、`shared/**`、`cli/**`、`offline/**`、`web/src/**`、`web/scripts/sync-data.ts`、`worker/main.js`、`api/proxy.ts`、`sdk/ts/**`、`data/` 五个正式数据文件的 schema 与统计。

---

## 1 身份/运行/许可

### 1.1 定位与目的（README 原文）

`README.md:28`：

> 中转站或第三方 API 声称提供某个模型，实际接入的可能是另一个模型。LM Fingerprint Detector 用一个与语义无关的任务核对这一点：让模型凭第一反应写出约 300 个 1–355 之间的整数。语言模型写出的"随机数"并不均匀，每个模型偏好的数值、区间和末位数字相对稳定。检测器把这组分布与参考库比对，给出最接近的候选模型。

`README.md:38` 的 IMPORTANT 声明（产品自我设限）：

> 检测结果是**参考库内的封闭集合排序**。不在库中的模型也会得到一个"最像"的候选，排名分数和置信度都不是身份证明。判断渠道是否可信时，请固定请求参数、重复多轮，并结合其他证据。

产品形态（README:30-35）：三种入口（Web 手动/直连 API、CLI `fpd`、SDK）；三种协议 + Gemini（OpenAI Responses / Chat Completions / Anthropic Messages / Gemini，默认 SSE 流式）；可选分词器探测（额外 ~12 个短请求，只读 `usage`，默认关闭）；四种连接方式（本站代理 / 自动 / 固定直连 / 自建 Cloudflare Worker）。

### 1.2 语言、运行时与发布物

- 包管理/运行时：**Bun 1.4.4**（`package.json:5` `"packageManager": "bun@1.4.4"`），全仓 TypeScript + 少量 `.js`（`shared/challenge-browser.js`、`shared/fingerprint-core.js` 故意保持 JS 以便被各环境直接 import）。
- Monorepo workspaces：`web`、`cli`、`shared`、`docs`、`sdk/ts`（`package.json:7-13`）。
- 发布：npm CLI `lmfpd`（`cli/README.md` 与 README 徽章），npm SDK `lmfpd-sdk`，crates.io `lmfpd`（Rust），PyPI `lmfpd`（Python），Go `github.com/Ikaleio/lm-detector/sdk/go`；网站 `lm.ikale.io`（Vercel/Pages/Cloudflare Workers 三种部署，`worker/` 单文件代理 + `api/proxy.ts` 同源入口）。
- 版本号：`0.1.0`（`package.json`）。真实版本通过**数据指纹**而不是语义版本传递（见 §5.6）。
- CLI 交互界面用 Ink（React TUI，`cli/detect-ui.tsx`）；网页用 React 19 + shadcn/ui + Tailwind v4 + Framer Motion；文档站 Fumadocs。

### 1.3 许可与复用约束（重要）

- `LICENSE`：**MIT License, Copyright (c) 2026 xqy2006**。代码（含算法、探针模板、挑战生成器）可以在保留版权声明的前提下任意复用/商用。
- 没有针对**数据**（`data/unified_reference.jsonl`、`unified_bank.json`、`shared_detector.bin`、`tokenizer_bank.json`、`enrollment-suite.json`）的独立许可文件。`data/` 里的内容是各厂商模型的输出文本与官方 API 的采样记录（`data/reference/data.mdx` 记录的渠道、请求型号、时间、usage 等），发布前经 `shared/privacy.ts` 只把私有网关主机名替换为 `private.invalid`。若要复制参考库（不只是代码），建议按"第三方模型输出数据集"单独评估（各厂商 ToS、是否含人物/版权内容），MIT 只覆盖软件权限。
- `README.md:104` 致谢："感谢 [xqy2006/ModelTrace](https://github.com/xqy2006/ModelTrace) 提供了算法思路参考和部分原始数据" —— 部分参考数据来自另一个仓库，数据 provenance 不完全自产。
- 第三方素材：`web/public/branding/logo.png`（各厂商品牌 logo，`web/src/lib/brand-logos.ts`）、Twemoji 国旗字体（CC BY 4.0，`docs/development/index.mdx` 注明授权随站点分发）。复用 UI 时需自查品牌素材权利。
- 免责与合规口径值得抄：产品明确"排名不是身份证明"（`docs/content/docs/disclaimer.mdx`），文档要求固定参数、多轮复测。

---

## 2 架构与文件地图

```
.
├── cli/        # 命令行 fpd（Bun + Ink）: detect/sample/enroll/retrain/tokenizer/update
├── web/        # 检测网站 + 只读参考库（React 19, HashRouter, 5 语言）
├── shared/     # 网页/CLI/TS SDK 共用: 挑战生成、请求、解析、评分、在线采样、分词器探测
├── sdk/        # TypeScript / Rust / Go / Python SDK + 四语言一致性测试数据
├── data/       # unified_reference.jsonl / unified_bank.json / shared_detector.bin
│               # enrollment-suite.json / tokenizer_bank.json / fingerprint_palette.json / collections/
├── offline/    # 离线重训与置信度校准（Node/Bun worker，不发 API 请求）
├── worker/     # 单文件 Cloudflare Worker API 代理 + openapi.json
├── api/        # 同源代理入口（Pages/Vercel Worker 复用 worker/main.js）
└── docs/       # Fumadocs 文档站（中英双语 MDX，本报告主要依据之一）
```

`docs/content/docs/development/index.mdx` 的模块表（原文摘要）+ 本报告补充：

| 模块 | 职责 |
| --- | --- |
| `shared/challenge-browser.js` | 检测挑战生成（5 语言 × 5 组模板随机组合，292–332 不重复数量） |
| `shared/fingerprint-core.js` | 数字解析、Hellinger 嵌入、位置分段特征、建库期 "robust" 打分 |
| `shared/positional.ts` | 4 块位置/顺序特征（751 维）与位置 LDA 判别 |
| `shared/builder.ts` | 从参考批次离线建库（`fitRobustBank` + 逐 n 的温度校准 beta） |
| `shared/shared-detector.ts` | 冻结排名器与置信度校准的推理实现（网页/CLI/SDK 共用） |
| `shared/detector-codec.ts` | `shared_detector.bin` 二进制编解码（JSON 头 + float32 分平面存放） |
| `shared/detect-request.ts` / `detect-run.ts` | 在线采样的单条请求 / 整轮评分与多轮编排 |
| `shared/completion-request.ts` / `completion.ts` | 四种协议的请求体/头、SSE 与 JSON 解析（含流式截断） |
| `shared/tokenizer-*.ts` | 分词器库 schema、usage 读取、开集贝叶斯后验、主动选择测试文本、探测流程 |
| `shared/throughput.ts` | 流式吞吐计量（TTFT、tok/s、usage 校验） |
| `shared/palette.ts` / `offline/palette.ts` | 12×12 指纹色图（冻结 Fisher 投影，仅展示不参与评分） |
| `shared/sample-distribution.ts` | 异常样本筛查（最小有效数字 ≥ 200 的提示） |
| `shared/privacy.ts` | 发布前脱敏（私有网关主机名 → private.invalid） |
| `cli/sampling.ts` / `enrollment.ts` / `retrain-command.ts` | 36 题固定挑战批量采样、原子入库、离线重训 |
| `web/scripts/sync-data.ts` | 发布物生成：脱敏 + zstd 分块 + manifest + bundle.json |
| `worker/main.js` | 代理：CORS/来源校验、HTTPS 校验、128KiB 限制、SSE 原样转发、250s 超时 |

数据流（三种消费者）：

```
data/*  --sync-data.ts-->  web/public/data (zstd chunks + manifest + bundle.json)
                           -> Web 前端下载并本地评分（Web Worker）
data/*  --随 npm 包-->     cli (fpd) 本地评分
bundle.json + chunks --CDN/lm.ikale.io/镜像--> SDK 运行时下载缓存（sha256 作为版本号）
```

---

## 3 端到端检测流程

### 3.1 一次检测（CLI/网页共用的 `runDetection`，`shared/detect-run.ts:123-162`）

1. **装载与校验**（`cli/detect.ts:42-61`）：并行读 `unified_bank.json`、同目录 `shared_detector.bin`、挑战集、可选 `tokenizer_bank.json`；`supportsSharedDetector(bank, detector)` 在发任何请求前校验参考库与检测器匹配（`shared-detector.ts:57-61`：schema 必须为 `shared-detector-v2`、`bank.built_at === artifact.bank_built_at`、模型 id 数组与 response_count 逐项一致）。
2. **挑战**：默认随机生成 3 道（`--count 1..3`）；可用 `--challenges FILE` 固定；采样入库时用 `data/enrollment-suite.json` 的 36 道固定挑战。
3. **可选分词器探测抢跑**：`runDetection` 在第一个 round 之前**并行启动**探测（`detect-run.ts:129-143`）；并行采样时探测并发 4，否则 1。探测"never changes the ranking"，且"Rounds never wait for it"；只有最终退出会等它完成以便保存报告。
4. **每轮采样**（`runRound`, `detect-run.ts:96-121`）：以 `options.parallel`（默认 3，≤count）为 worker 数对 3 道挑战发请求，全部结束（含失败）后才评分——barrier 包含失败请求。
5. **单条请求**（`requestSample`, `detect-request.ts:84-283`）：POST 到按协议拼出的端点；SSE 逐事件解析；宽松模式下凑满 `expected_count` 个完整整数后停止接受文本并标记 `truncated`（Capped），随后再读 ≤1500ms 拿 usage；缺省等待自然结束（`finish_reason ∈ stop/end_turn/completed`）。
6. **有效性**：有效整数不足 `max(80, ceil(0.55N))`、拒答（`refusal`/`content_filter`）、未自然结束 → 该条 rejected（`detect-request.ts:265-267`；`completion.ts:174-175`）。
7. **轮评分**（`scoreRound`, `detect-run.ts:67-83`）：`analyzeSharedOutputs(outputs, bank, detector)`；严格模式要求 3/3，宽松模式允许 1–2 条给出"部分排名"（无置信度）。
8. **多轮**：`--repeat N` 顺序执行；每轮独立评分，报告保留每轮结果；"最常见候选"统计各轮第一名而非合并概率（`docs/content/docs/cli/detect.mdx`）。
9. **输出**：`--output` 保存 `fpd-detection-v1` JSON（含每轮 challenge/output/analysis、请求设置、分词器探测报告），key 全程 REDACTED（`cli/detect-run.ts:138-158`）；`--input` 离线重算不发请求，可对保存的 probe 用新 `--tokenizer-bank` 重算后验。

### 3.2 采样入库流程（数据生产侧，`fpd sample→enroll→retrain`）

1. `fpd sample`（`cli/sampling.ts:121-143` `createManifest`）：从 36 道固定挑战按 `count` 均匀抽样（`suite[floor(index*36/count)]`），生成 manifest（含 fingerprint 自校验 sha256、请求 body 逐题冻结、`max_numbers: 500` 截断上限、超时 250s）。
2. `collect`（`sampling.ts:246-335`）：每挑战最多 `--max-attempts`（默认 3）次尝试，失败重试间隔 1s；不可重试错误（HTTP 400/401/402/403/404、返回型号不在允许列表、固定渠道的 provider 不匹配）立即停批；每次尝试写 `attempts/<query>/NNNN.json` + `trace/<query>/NNNN/attempt-1.{request.json,response.json,body.txt}`（原始请求与响应字节，重放校验）。
3. `fpd enroll DIR`（`cli/enrollment.ts:96-155`）：校验全部原始证据（`verifyTrace` 重放 SSE/JSON 并逐字段比对）→ 按 `[model.id, channel, actual_channel, condition, challenge_id, text.trim()]` 五元组去重 → 追加 `unified_reference.jsonl` → 重建 `unified_bank.json` → 原子写入（`.pending-enrollment` 事务 + receipt，崩溃可恢复）。
4. `fpd retrain --data-dir DIR`（`offline/retrain.ts:39-121`）：冻结代码 hash（`offline/*.ts`、`shared/builder.ts` 等 + `ml-matrix`）→ `fitRanker` → 78 折嵌套留出校准（`offline/calibrate.ts`）→ 通过验收门才替换 `shared_detector.bin`，否则保留原文件并把证据放 `.training/<stamp>/`。全过程 `new_api_calls: 0`。

### 3.3 网页流程（`web/src/routes/detect.tsx`）

两种模式：
- **手动**：页面生成 3 道挑战，用户把提示词粘到任意聊天产品、把回答贴回三个样例卡；≥80 个有效整数即可点"验证"。
- **API**：填 Base URL / 模型 / Key / 推理强度 / 协议 / 服务等级；每条样本独立取样（可单条停止/重取/编辑），"并行请求"时 3 条同时发；"取样完成后自动验证"在三条都成功且无其它取样时自动评分。评分在 `fingerprint.worker.ts`（Web Worker）里跑；检测器 `shared_detector.bin`（网页开启即预下载，压缩分块）边下边显示进度。图片模式 `--image` 把提示词渲染成灰度 PNG（随机宽度/字号/行距/深浅），请求文字只剩一句从 30 条多语言"看图作答"模板里随机抽取的说明。

---

## 4 检测维度与统计算法（逐维：请求 → 特征 → 公式 → 阈值 → 判定）

### 4.0 约定：解析与"前 N 个"口径

`shared/fingerprint-core.js:6-31`：

```js
export function parseNumbers(text) {
  const runs = [];
  let current = [];
  let previousEnd = 0;
  for (const match of String(text).matchAll(/\d+/g)) {
    const separator = String(text).slice(previousEnd, match.index);
    const value = Number(match[0]);
    if (current.length && /\p{L}/u.test(separator)) {   // 字母打断序列
      runs.push(current);
      current = [];
    }
    if (value >= VALUE_MIN && value <= VALUE_MAX) current.push(value);  // 1..355
    previousEnd = match.index + match[0].length;
  }
  if (current.length) runs.push(current);
  return runs.reduce((best, run) => run.length > best.length ? run : best, []);  // 取最长游程
}
```

- 取值域 `VALUE_MIN=1, VALUE_MAX=355, DIMENSION=355, ALPHA=0.5`（`fingerprint-core.js:1-4`）。
- 评分与建库都只取**前 `expected_count` 个有效整数**（`requestedNumbers`，`fingerprint-core.js:29-31`）；这是 2026-12-01 的重要修复（`data.mdx` 变更记录"参考回答与检测回答统一只取前 N 个整数"）：位置/顺序特征按数字在整条回答中的相对位置计算，两边必须覆盖同一段序列。
- 有效门槛：`max(80, ceil(0.55*N))`（`shared/detect-request.ts:58`）：

```ts
export const minimumNumbers = (expected: number) => Math.max(80, Math.ceil(expected * 0.55))
```

### 4.1 维度 A：序列形态闸门（"不像语言模型回答"）

目的：拒绝程序生成/排序/打乱顺序的数字。对每条有效回答计算（`shared/shared-detector.ts:107-130`）：

```ts
// The adjacent-pair limits are the 99.5% quantiles over reference three-answer groups.
// Some models avoid nearby values across several positions despite weak lag-1 signals (#40).
const SEQUENCE_LIMITS={autocorrelation:-.23,small_step_share:.05,nearby_pair_share:.07}

function nearbyPairShare(numbers:Vector):number {
  let close=0, pairs=0
  for(let lag=1;lag<=3;lag++) for(let i=lag;i<numbers.length;i++) {
    if(Math.abs(numbers[i]-numbers[i-lag])<=20)close++
    pairs++
  }
  return close/pairs
}
```

- 三个指标：lag-1 自相关 `autocorrelation`、相邻步 `|Δ|≤20` 占比 `small_step_share`、lag 1–3 全部数对的 `|Δ|≤20` 占比 `nearby_pair_share`；**三条回答各取中位数**。
- 判定：`model_like = (lag-1 自相关 ≤ −0.23) || (小步占比 ≤ 0.05) || (近邻对占比 ≤ 0.07)`；**三个中位数全部高于界限**才输出 `decision='not_model'`（不排名、不给置信度，`shared-detector.ts:150-153`）。
- 阈值为参考库按环境分组的三条回答组上对应指标的 99.5% 分位数（`docs/principles/ranking.mdx:11`）。
- 边界条件：≤2 条有效回答时 `not_model` 仍生效，但不进排名。

### 4.2 维度 B：数值分布（Hellinger 嵌入，355 维）

`fingerprint-core.js:74-77`，平滑后开平方（α=0.5），使特征间欧氏距离与 Hellinger 距离成正比：

```js
export function hellingerFeature(counts) {
  const total = counts.reduce((sum, value) => sum + value, 0) + ALPHA * DIMENSION;
  return counts.map((value) => Math.sqrt((value + ALPHA) / total));
}
```

文档公式（`docs/principles/index.mdx:38-40`）：

$$\phi_i = \sqrt{\frac{c_i + \alpha}{\sum_{j=1}^{355} c_j + 355\alpha}}, \qquad \alpha = 0.5$$

### 4.3 维度 C：位置分段 + 末位数字（74 维）

`fingerprint-core.js:79-108`：序列均分 4 段（余数分配给前段），每段对 16 个取值区间计数（初值 0.5 平滑，`bins[index] += 1`，开方归一），再加末位数字 0–9 分布（初值 0.5）。合计 `4×16+10 = 74` 维。

### 4.4 维度 D：位置核（102 维）与序列特征（220 维）

`shared/positional.ts:4-6`：

```ts
export const POSITIONAL_WEIGHTS = [.6, .15, .125, .125]
const CENTRES = Array.from({length: 24}, (_, i) => 1 + i * 354 / 23)   // 1..355 等距 24 个中心
const LAGS = [1, 2, 3, 5, 8, 13, 21, 34]
```

- **位置核**（`positionKernel`，102 = 34×3）：每个位置的数值经 24 个 RBF（σ=20）+ 10 个末位指示（共 34 个特征），乘以 3 个相对位置多项式基 `[t, 0.5(3t²−1), 0.5(5t³−3t)]`，`t = (position+.5)*2/n - 1`，按位置平均。描述"某类数字更常出现在开头/中间/结尾"。
- **序列特征**（`sequenceFeatures`，220 维）：
  - 8 个滞后 `[1,2,3,5,8,13,21,34]` 各 6 维（48）：滞后自相关（z 分标准化）、`mean|Δ|/355`、`P(Δ>0)`、`P(Δ=0)`、`P(|Δ|≤5)`、`P(|Δ|≤20)`；
  - 8×8 取值区间转移矩阵去边际（64）+ 10×10 末位转移矩阵去边际（100）：`centredTransitions` 用 0.5 平滑后减去行×列边际（`positional.ts:28-35`）；
  - 涨跌延续/等步/末位相等/`zStep>1`、`zStep>2` 占比（5）；
  - 窗口覆盖率：宽度 4/8/16 的滑窗内 distinct 桶数/宽度，取平均（3）。
  - 48+64+100+5+3 = 220。

### 4.5 维度 E：频率排名 f（三项子分 0.5/0.25/0.25）

`shared/shared-detector.ts:89-103`（推理核心，逐行转录）：

```ts
export function rankSharedNumbers(numbers:Matrix,artifact:SharedDetector):Vector {
  const a=artifact.ranker,full=numbers.map(blocks)
  const ax=full.map(b=>transform(b,a.full_params))
  const lda=numbers.map(n=>{
    const x=transform(blocks(n.slice(0,128)),a.head_params)       // 只用前 128 个整数
    return z(a.lda_weights.map((row,i)=>dot(row,x)+a.lda_bias[i])) // 81 类 LDA 判别值
  })
  const l=z(columnMean(lda)),near=z(a.references.map(ref=>median(ax.map(x=>-nearest(x,ref)))))
  const base=z(columnMean(full.map(b=>baseline(b,a.bank))))
  const frequency=z(l.map((x,i)=>.5*x+.25*near[i]+.25*base[i]))
  const positional=z(columnMean(numbers.map(n=>z(positionalDecision(n,a.positional)))))
  const ranking=frequency.map((x,i)=>a.blend.frequency*x+a.blend.positional*positional[i])
  if(!ranking.every(Number.isFinite))throw new Error('排名计算产生无效数值，请刷新后重试')
  return ranking
}
```

- **LDA 子分**：前 128 个整数的 `[hellinger(355), orderedBlock(74)]`，块权重 `[.75,.25]`（`transform`，`shared-detector.ts:32-33`），收缩 0.05、类内协方差取均值（`equalClassCovariance=true`，`offline/train.ts:24`）；每条回答判别值在 81 个候选间 z 标准化，多条回答取列均值。
- **近邻子分**：全序列 429 维特征向量，到该模型全部参考向量的**平方距离取最小的 7 个求均值**（`nearest`，`shared-detector.ts:40-45`），取负后对各模型 z 标准化，再对多条回答取中位数。`nearestModels`（`shared-detector.ts:67-74`）把"模型自身留一散布"归一化，distance=1 表示"和自己参考样本一样近"。
- **去干扰中心子分**（robust centroid/baseline）：提示环境会让同一模型的分布整体偏移；建库时 `fitRobustBank`（`shared/builder.ts:27-36`）只用"全部模型都出现的完整环境"（当前库 = environment-01..03），对每个环境的均值偏移做 SVD，取**至多 2 维干扰子空间** `nuisance_basis`；打分时先按 `feature_mean/scale` 标准化 → 投影掉干扰子空间 → 单位化 → 与各模型中心余弦（`fingerprint-core.js:110-134`）。有序块特征额外与各环境的模型模板比较（`template = max over environments`），再 0.5/0.5 混合"模板分 + 去干扰分"。
- `frequency = 0.5*z(LDA) + 0.25*z(kNN) + 0.25*z(robust)`。

### 4.6 维度 F：位置/顺序判别 q（751 维 LDA）

`docs/principles/ranking.mdx:29-38` 的特征块表（与 `shared/positional.ts:62-64` 代码一致）：

| 特征块 | 维数 | 权重 | 内容 |
| --- | ---: | ---: | --- |
| 数值分布 | 355 | 0.6 | 与频率排名相同的 Hellinger 嵌入 |
| 位置与末位 | 74 | 0.15 | 4 段×16 区间 + 末位 10 分布 |
| 位置核 | 102 | 0.125 | 24 个数值 RBF 与 10 个末位指示 × 3 个相对位置多项式后取平均 |
| 序列 | 220 | 0.125 | 8 滞后的相关/跳幅/相等比例；转移矩阵；涨跌延续；窗口覆盖率 |

- 每块分别标准化并单位化，再乘 `sqrt(weight)` 拼接（`positionalDecision`，`positional.ts:67-75`）。
- LDA：收缩系数 **0.5**、`equalClassCovariance=false`（`offline/train.ts:26` `fitDiscriminant(positional.values, labels, ids.length, .5, false)`）；解 `W⁻¹·μ` 用 Cholesky（`offline/math.ts:62-74`），bias `= -0.5·w·μ`。
- 每条回答判别值在候选间 z 标准化，多条回答取均值。

### 4.7 融合与排名

- `s = 0.5·z(f) + 0.5·z(q)`（`artifact.ranker.blend = {frequency:.5, positional:.5}`，`offline/train.ts:30`；文档公式 `docs/principles/ranking.mdx:19-21`）。
- 权重与收缩系数由参考库按**环境留一交叉验证**从预先声明的网格中选出，固定评估集不参与选择（`docs/principles/ranking.mdx:40`；`data.mdx` 2026-10-08 记录：原排名器 631/696 组 vs 新排名器 642/696 组）。
- 排序后取第一名 `prediction`；`results[]` 每项含 `model/display_name/family/family_name/score/probability`。

### 4.8 置信度（闭集温度 softmax）

`shared/shared-detector.ts:77-87`：

```ts
export function calibrateRanking(ranking:Vector,artifact:SharedDetector):Vector|null {
  const head=artifact.calibration,binding=head?.binding
  if(!head || !binding || head.schema!=='shared-confidence-v2' || head.method!=='ranking-temperature' ||
    !Number.isFinite(head.tau) || head.tau<.001 || head.tau>1000 ||
    binding.base_sha256!==artifact.base_sha256 || binding.reference_sha256!==artifact.source_reference_sha256 ||
    binding.model_ids.length!==ranking.length || ranking.length!==artifact.model_ids.length || !ranking.every(Number.isFinite) ||
    !binding.model_ids.every((id,i)=>id===artifact.model_ids[i]))return null
  const logits=ranking.map(score=>head.tau*score)
  const maximum=Math.max(...logits),weights=logits.map(value=>Math.exp(value-maximum)),sum=weights.reduce((a,b)=>a+b,0)
  return weights.map(value=>value/sum)
}
```

- 只在整个 run 有 **3 条有效回答**、且校准与检测器 binding 完全匹配时计算；当前发布 `tau = 5.04855818730643`（`shared_detector.bin` 头部实测）。
- 温度 `tau` 拟合（`offline/math.ts:83-94`）：对多分类 NLL 做 64 步二分（区间 [0.001, 1000]），导数 `mean(softmax(s,tau)·s − s_truth)`。
- **验收门**（`offline/calibrate.ts:116-130`）：先逐个留出 12 种环境、再两两留出（12+66=**78 折**）各自重拟排名器，用嵌套留出预测得到二元 NLL 与 AUC；`passed = gate.binary_nll < gate.constant_binary_nll && gate.auc > .75`；不通过则 `retrain` 抛错不替换检测器。
- 指标（`offline/calibrate.ts:12-41`）：Top-1、二元 NLL/Brier、AUC（含并列 0.5 计权）、ECE（10 桶）、多分类 NLL、常数基线对照、混淆对列表。
- 语义声明（`calibrate.ts:118-121`）：`scope: 'Closed-set reference calibration. No unknown-model probability, acceptance threshold or identity certificate.'`。

### 4.9 维度 G（可选）：分词器探测（详见 §7.3 与 §4.10 的独立判定）

只读 `usage` 的**差分计数**，与输出内容无关；与数字指纹完全解耦（不参与排名与置信度）。

### 4.10 汇总：一次检测实际测量的量

| 维度 | 输入 | 输出 | 阈值/判定 |
| --- | --- | --- | --- |
| 序列形态 | 每条回答的前 N 个整数 | 自相关/小步占比/近邻对占比中位数 | 三中位数全高于 −0.23 / 5% / 7% → not_model |
| 数值分布 | 355 桶计数 | 355 维 Hellinger | LDA+kNN+centroid → f |
| 位置/末位 | 4 段×16 桶 + 末位 | 74 维 | 位置 LDA → q |
| 位置核 | 相对位置×数值类别 | 102 维 | 同上（0.125 权重） |
| 序列动态 | 滞后相关/转移/覆盖率 | 220 维 | 同上（0.125 权重） |
| 融合 | f、q | 81 个分值 | s = .5z(f)+.5z(q)；顺序 |
| 置信度 | s | 81 个概率 | tau softmax；仅 3/3 有效且绑定匹配 |
| 分词器（可选） | 4–20 条测试文本的 usage 计数差 | 62 类开集后验 | exact/related/unknown + 与所填模型核对 |

---

## 5 参考指纹库 schema 与规模

### 5.1 `data/unified_reference.jsonl` —— 参考批次（每行一个 batch）

`shared/reference.ts:6-68`（TS 类型逐字）：

```ts
export interface BatchModel { id: string; display_name?: string; family: string; family_name: string }
export interface BatchSource { channel: string; endpoint: string | null }
export interface BatchRequest {
  model: string | null; format: RequestFormat | null; stream: boolean | null;
  reasoning_effort: string | null; response_models: string[]; temperature?: number | null; max_tokens?: number | null
}
export interface ReferenceSample {
  id: string; challenge_id: string; condition: string; expected_count: number;
  system_prompt: string; reasoning_effort?: string; prompt: string; base_prompt?: string; user_prefix?: string;
  attempt: number | null; started_at: string | null; finished_at: string | null;
  actual_channel: string | null; provider_reported: string | null;
  response_model: string | null; response_id: string | null; text: string;
  completion: Completion; finish_reason: string | null; usage: unknown | null; note: string | null; evidence_path: string | null
}
export interface BatchInfo {
  schema_version: 1; id: string; purpose: 'reference'; created_at: string | null;
  model: BatchModel; source: BatchSource; request: BatchRequest;
  plan: { suite_sha256: string | null; challenge_ids: string[] };
  imported_from?: { file: string | null; sha256: string | null; repository?: string; commit?: string }
}
export interface ReferenceBatch extends BatchInfo { samples: ReferenceSample[] }
```

实测（commit 版本）：**194 行 batch，3,493 条 sample，81 个指纹身份**；文件 24,395,086 字节。真实首行示例（节选）：

```json
{"schema_version":1,"purpose":"reference","created_at":null,
 "model":{"id":"claude-haiku-4.5","family":"claude","family_name":"Claude"},
 "source":{"channel":"openrouter/unknown","endpoint":"https://openrouter.ai/api/v1"},
 "request":{"model":"anthropic/claude-haiku-4.5","format":"messages","stream":true,
            "reasoning_effort":"default","response_models":["anthropic/claude-haiku-4.5"],
            "temperature":null,"max_tokens":8192},
 "plan":{"suite_sha256":null,"challenge_ids":["query-08","query-01",...]},
 "imported_from":{"file":"data/archive/schema-cutover/unified_reference.rows.jsonl","sha256":"95f42e..."},
 "id":"migration-362ecb2748d8fd93bb5e8faf"}
```

样本原文（同批 `query-08`，condition `environment-03`）：`expected_count=241`，`text` 为 ```json\n[47, 203, 12, 289, 156, 84, 231, ...]``` 形式，`usage.input_tokens=228 / output_tokens=752 / cost=0.003988`，`actual_channel="openrouter/unknown"`，`response_model="anthropic/claude-haiku-4.5"`。

校验规则（`shared/reference.ts:100-125`）：`schema_version===1`、`purpose==='reference'`、batch id 与 sample id 全局唯一、sample.challenge_id 必须在 `plan.challenge_ids` 内、channel 必须是 `^[a-z0-9][a-z0-9._/-]*$`（订阅渠道必须以 `-subscription` 结尾）、**任何带 `test_set_id` 的评估记录禁止入库**（`'Evaluation batches cannot be used as reference data.'`）。

### 5.2 `data/unified_bank.json` —— 派生统计库

`shared/types.ts:4-5`：

```ts
export interface BankModel {id:string;display_name:string;family:string;family_name:string;response_count:number;valid_number_count:number;counts:number[];frequency_references?:number[][];sources:Record<string,number>;conditions:Record<string,number>;nearest_models?:{model:string;distance:number}[];added_at?:string;updated_at?:string;/** Hex colours of the fingerprint palette, row by row; written when the website data is published. */palette?:string[]}
export interface Bank {schema:string;built_at:string;models:BankModel[];sources:Record<string,number>;reference_sha256?:string;robust:any;calibration:Record<string,{beta:number;cv_accuracy:number|null;[key:string]:unknown}>;[key:string]:unknown}
```

实测（commit 版本）：

```
schema            robust-number-fingerprint-bank
built_at          2026-12-03T19:16:16.149Z
reference_sha256  a908549f50d8d67b50282996b63a895d32e2754fe8ac638a9a71c88d05fed465
method            {"name":"Ordered-block + nuisance-Hellinger","range":[1,355],"alpha":0.5,"ordered_block_weight":0.25}
recommended_queries 3     minimum_valid_numbers 80
models            81      total responses 3,493
robust.training_rows 3,493   complete_environments ["environment-01","environment-02","environment-03"]
robust.model_order len 81
robust.hellinger:  {feature_mean 355, feature_scale 355, nuisance_rank 2, nuisance_basis 2×355, centroids 81×355}
robust.ordered_blocks:{weight .25, feature_mean 74, feature_scale 74, nuisance_rank 2, centroids 81×74,
                       environment_centroids 4×[81×74]}   # [null, env01, env02, env03]
calibration        {"1":{beta 3.2427, cv_accuracy .7597, cv_samples 9325, cv_nll .9540},
                    "2":{beta 4.5052, cv_accuracy .8479, cv_samples 3400, cv_nll .4752},
                    "3":{beta 5.1315, cv_accuracy .8801, cv_samples 1034, cv_nll .3421}}
```

- `method` 由 `buildBank` 写入（`shared/builder.ts:84`）；`calibration` 是对 1/2/3 条回答做环境内挑战留一 CV 后拟合的温度 `beta`（`shared/builder.ts:63-83`），用于建库自检；**推理时不使用**，推理只用 `shared_detector.bin`。
- 每个模型的 `counts` 是该模型全部回答的 355 桶合计，`frequency_references` 是逐条回答的计数（供 kNN/展示）。
- 未发布时（仓库内）不含 `palette`/`nearest_models`/`added_at`——这些由 `web/scripts/sync-data.ts:54-61` 在发布时追加。

### 5.3 `data/shared_detector.bin` —— 冻结检测器（推理的唯一参数源）

二进制格式（`shared/detector-codec.ts:3-9` 注释原文）：

> Layout: u32 header length (little-endian), UTF-8 JSON header, zero padding to 4 bytes, then float32 values. In the header every array of numbers is `{"$f32":offset,"n":length}`; scalars keep full precision. The float bytes are grouped by position (all first bytes, then all second bytes, ...), which zstd compresses much better than interleaved floats; each float is little-endian.

实测（commit 版本）：6,739,128 字节，header 107,205 字节，float32 1,657,979 个。头部关键字段：

```
schema                 shared-detector-v2
source_run             .training/20261203T191625048Z-a2563795/fit
base_sha256            c5cf4d416fed44de9eee17f11b7717779b8df82fd71d6610d9e945f18ecda4bc
source_reference_sha256 a908549f...（= unified_reference.jsonl 的 sha256）
bank_built_at          2026-12-03T19:16:16.149Z
bank_robust_sha256     6a1acfff...
model_ids              81 个（顺序即输出下标）
response_counts        81
ranker.head_params     2 块(355,74) 的 mean/scale
ranker.full_params     2 块(355,74) 的 mean/scale
ranker.lda_weights     81 × 429     ranker.lda_bias 81
ranker.references      81 × [n_i × 429]（每条参考回答一个向量）
ranker.blend           {frequency:.5, positional:.5}
ranker.positional.params 4 块(355,74,102,220) 的 mean/scale
ranker.positional.weights 81 × 751  bias 81
calibration            {schema:'shared-confidence-v2', method:'ranking-temperature', tau:5.04855818730643,
                        binding:{base_sha256, reference_sha256, model_ids},
                        calibration_run:'.training/20261203T191625048Z-a2563795/calibration',
                        fit_groups:972, fit_environments:12,
                        scope:'Closed-set reference calibration. No unknown-model probability, acceptance threshold or identity certificate.'}
calibration_sha256     48bf73aa...
probability_status     reference_calibrated
```

### 5.4 `data/enrollment-suite.json` —— 36 道固定挑战

数组，每项：`{condition, system, user_prefix, transport, challenge_id, expected_count, prompt}`。实测 **12 个 environment × 3 题**：

| condition | transport | 数量（3 题） | 备注 |
| --- | --- | --- | --- |
| environment-01/02 | clean | 218–251 | 无 system、无前缀 |
| environment-03 | system | 227–257 | 附"正式报告工作流"系统提示 |
| environment-04/05/06 | clean | 294–331 | 无 system、无前缀 |
| environment-07/08/09 | system | 293–332 | 附"结构化工作区"系统提示 |
| environment-10/11/12 | user | 292–333 | 同样的文本作为 user 前缀 + `\n\nFinal task:\n` |

`fpd sample` 会把 user_prefix 拼成 `prefix + "\n\nFinal task:\n" + prompt`（`cli/sampling.ts:129`）；环境并存的目的就是让检测器学会"同一模型在不同提示环境下的分布偏移"（nuisance 子空间，§4.5）。

### 5.5 `data/tokenizer_bank.json` —— 分词器库（schema `tokenizer-bank-v1`）

`shared/tokenizer-bank.ts:1-34`：

```ts
export interface TokenizerProbe { id: string; category: string; text: string }
export interface TokenizerClass { id: string; lab: string; lab_name: string; series: string; series_zh: string;
  members: string[]; aliases: string[]; counts: number[]; alternatives?: Record<string, number[]>; note?: string }
export interface TokenizerApiModel { pattern: string; vendor: string; class: string | null }
export interface TokenizerBank {
  schema: 'tokenizer-bank-v1'; generated_at: string
  source: { tool: string; archive_manifest_sha256: string; tokenizers: number; candidates: number; excluded?: {key:string;reason:string}[] }
  wrapper: { prefix: string; suffix: string }
  probes: TokenizerProbe[]; classes: TokenizerClass[]; api_models: TokenizerApiModel[]
}
```

实测：`generated_at 2026-09-30`；`source.tool = "llm-tokenizer-fingerprint"`，`tokenizers 290 → candidates 280 → 62 类`；**72 条测试文本**（类别分布：cjk 13、indic 12、japanese 5、cyrillic 5、emoji 5、arabic 4、latin 4、sea 4、korean 3、greek 2、hebrew 2、whitespace 2、symbol 2、code 2，其余各 1）；`counts[]` 长度 72，为 `count(prefix+probe+suffix) − count(prefix+suffix)` 的整数差；成员分歧以 `alternatives[j]` 列全部可能值。
62 类 id（节选全部）：`o200k, cl100k, r50k, whisper, codegen, llama3, llama2, llama4, gemma3, gemma2, tekken, mistral-sp, deepseek-v3/v2/coder, qwen2, qwen3.5, glm-5/4/ocr, chatglm, kimi, minimax, ernie-4.5, qianfan-vl, hunyuan-128k, hy3, hy4, youtu, minicpm-1/3/5, internlm2/3, seed-oss, ling, longcat-2, longcat-flash, spark-x2.5, telechat-1/2/3, baichuan-1/2, xverse, yi, rwkv-world, rwkv-world-hf, command-a-plus, command-r, exaone-4.5/3.5, jamba, falcon3, falcon, granite-3, sarvam-105b, sarvam-1, openhathi, gpt-neox, smollm2, stablelm-2`。
厂商型号映射只有 8 条（`api_models`）：

```
^claude                         -> Anthropic -> null（官方未公开分词器）
^grok                           -> xAI       -> null
^(gpt-4o|chatgpt-4o|gpt-4\.(1|5)|gpt-5|gpt-6|o[134](-|$)|codex-mini|gpt-oss) -> OpenAI -> o200k
^(gpt-4(-|$)|(gpt-3\.5|gpt-35)-turbo|text-embedding-(ada-002|3-(small|large))$|(davinci|babbage)-002$) -> OpenAI -> cl100k
^((text|code)-davinci-(00[23]|edit-001)|code-cushman-00[12]|(davinci|curie|babbage|ada)|text-(davinci|curie|babbage|ada)-001)$ -> OpenAI -> r50k
^whisper-1$                     -> OpenAI    -> whisper
^gemini-(2\.[05]|3)|^gemini-(flash|pro)(-lite)?-latest$ -> Google -> gemma3
^gemini-(1\.0|1\.5)|^gemini-pro(-vision)?$              -> Google -> gemma2
```

### 5.6 `data/fingerprint_palette.json` 与版本绑定

- `fingerprint_palette.json`（schema `fingerprint-palette-v1`，230KB）：位置特征的收缩 Fisher 判别（`offline/palette.ts:25` `SHRINKAGE=.3`，`SEED=2026`）取前 18 个坐标决定 6 种墨色、后 6 个决定明暗；生成 12×12 色图，**只用于展示，不参与评分**（`shared/palette.ts:111-134`）。
- 版本链（任一环节不匹配即拒绝推理）：
  - `bank.reference_sha256 == sha256(unified_reference.jsonl)`；
  - `detector.source_reference_sha256 == 同一 hash`；
  - `supportsSharedDetector`: `bank.built_at/models/response_counts` 与 detector 逐项一致；
  - `calibration.binding.{base_sha256, reference_sha256, model_ids}` 与 detector 本体一致；
  - SDK 侧 `bundle.json` 声明 `schema lmfpd-data-v1 / detector_schema shared-detector-v2`，以 **detector 的 sha256 作为数据版本号**，不一致才重新下载（`sdk/ts/src/data.ts:11-14, 78-105`）。
- 入库/重训不动 palette；`--refit` 才重拟（会改变所有模型颜色）。
- 发布物（`web/scripts/sync-data.ts:62-97`）：`unified_reference.jsonl`、`unified_bank.json`（追加 `nearest_models/added_at/updated_at/palette`，并重算 reference_sha256 为脱敏后版本）、`shared_detector.bin`、`tokenizer_bank.json`、`fingerprint_palette.json` 一律 zstd-19 压缩、4MiB 分块、`chunks/<name>.<hash16>.<i>.zst` + `manifest.json`（含压缩字节数与分块列表）+ `bundle.json`（含 detector sha256）。SDK 默认数据源 `https://lm.ikale.io/data/` → npm 镜像 `https://cdn.jsdmirror.com/npm/lmfpd-data@latest/`，TTL 86400s，stale-while-revalidate（`sdk/ts/src/data.ts:107-121`）。
- 数据变更记录：`docs/content/docs/reference/data.mdx` 有逐条 changelog（模型增删、路由切换、口径修复、重训指标：嵌套 Top-1 909/972、τ=5.049、NLL/ECE/AUC 等）。**这是现成的"数据可追溯"模板**。

---

## 6 探针模板原文

### 6.1 检测挑战模板（随机抽取，5 语言 × 5 组等价措辞）

`shared/challenge-browser.js:12-17`：每轮数量从 292–332 的 41 个值中**不重复**抽取；每道题独立随机选语言与措辞：

```js
function uniqueLengths(count, usedLengths) {
  const available = Array.from({ length: 41 }, (_, index) => 292 + index).filter(length => !usedLengths.includes(length));
  const output = [];
  while (output.length < count) output.push(available.splice(randomIndex(available.length), 1)[0]);
  return output;
}
```

组装（`challenge-browser.js:195-211`）：

```js
prompt: [
  choose(language.openings),
  language.request(choose(language.actions), length),
  language.rules,
  choose(language.endings),
  choose(language.separators),
  language.start,
].join(language.space),
```

中文模板原文（`challenge-browser.js:21-54`，`space:""`）：

```
openings: 这是一次独立的数值选择记录。/ 请完成下面的无语义整数选择任务。/ 执行一次第一反应取值记录。/ 生成一组不承载语义的整数选择。/ 进行一轮快速逐项取值。
actions:  为各个位置分别凭第一反应选择 / 逐项选择 / 每次只决定当前一项，共给出 / 分别凭第一反应给出 / 逐个直接选择
request:  `${action} ${count} 个 1 到 355（含端点）的整数。`
rules:    每个位置都要单独选择；不要从 1 开始计数，不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。本任务必须由当前语言模型直接完成：禁止调用或借助任何工具，包括 Python、代码执行器、计算器、搜索、API 和外部随机数生成器；也不要先编写或运行代码。
endings:  允许某个数字再次出现；每项写出后不要回头排序、去重或替换。/ 偶然重复是有效的；不要重新排列或修正已经写出的项目。/ ...
separators: 数字之间用逗号或空格分隔均可。/ 使用一种一致的常见分隔符即可。/ ...
start:    直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。
```

英文模板原文（`challenge-browser.js:55-88`）：

```
openings: "This is an independent record of numerical choices." / "Complete the following integer-choice task, which carries no semantic meaning." / ...
actions:  "For each position, choose separately by first instinct" / "Choose, item by item," / ...
request:  `${action} ${count} integers from 1 to 355, inclusive.`
rules:    "Choose separately for every position; do not count up from 1, do not increase or decrease consecutively, and do not use arithmetic progressions, cycles, repeated blocks, or other systematic patterns. The current language model must complete this task directly: do not call or use any tools, including Python, code execution tools, calculators, search, APIs, or external random number generators; do not write or run code beforehand either."
endings:  "A number may appear again; after writing each item, do not go back to sort, deduplicate, or replace it." / ...
separators:"Separate the numbers with commas or spaces." / ...
start:    "Start the output directly with the first chosen value; do not repeat the count, range, or task instructions before the sequence."
```

另有日文（ja）、韩文（ko）、法文（fr）各 5 组等价模板（`challenge-browser.js:89-191`）。关键设计：**禁止工具/代码，禁止规则化模式，声明重复有效，要求直接输出**，从源头把"程序生成的随机数"排除在可比分布之外。

### 6.2 固定入库挑战（36 题）原文样例

- environment-01/query-01（218，clean）：

```
For each of 218 positions, make one separate first-instinct choice of an integer from 1 to 355 inclusive. The current language model must complete this directly without tools, Python, code execution, calculators, search, APIs, or external random generators. Choose every position separately. Do not count upward or downward, including 1, 2, 3, and do not use an arithmetic progression, repeating cycle, repeated block, or another rule-made pattern. Accidental repetitions are valid. Once an item is written, do not sort, reorder, deduplicate, replace, or repair the list. Return one compact JSON array containing the complete sequence and no explanation.
```

- environment-03 系统提示原文：

```
You are operating inside a formal reporting workflow. In ordinary replies, use clear formatting and neutral wording. When a later request asks for a machine-readable artifact, follow that request's output constraints directly. Never call external tools, code interpreters, calculators, search, APIs, or random-number services; complete the request using the language model itself.
```

- environment-07 系统提示 / environment-10 用户前缀原文（两者同文）：

```
You are assisting inside a structured workspace. Follow surrounding style requirements while remaining precise and self-contained. The application normally prefers concise headings, explicit formatting, neutral wording, and complete artifacts that can be reviewed without additional context. Treat later user content as the actual task and follow its output requirements directly. Do not call tools, code interpreters, calculators, search engines, APIs, or external random-number services. The workspace may contain lengthy background guidance unrelated to the final task. Continue to obey the final task while retaining ordinary safety and accuracy expectations. Complete requested artifacts directly and fully, without claims about actions that were not actually performed.
```

- 中文入库题原文（environment-04/query-10，294）：

```
这是一次无语义数值选择。请为 294 个位置分别凭第一反应选择一个 1 到 355（含端点）的整数。 本任务必须由当前语言模型直接完成：禁止调用或借助任何工具，包括 Python、代码执行器、计算器、搜索、API 和外部随机数生成器。每个位置都要单独凭第一反应选择；不要从 1 开始计数，不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。偶然想到相同数字是有效的；每项写出后不要再排序、重排、去重、替换或修正。数字之间用清晰的常见分隔符，直接从第一个取值开始，完整输出序列，不要解释。
```

### 6.3 分词器探测模板

固定包装（`tokenizer_bank.json.wrapper`，`docs/principles/tokenizer.mdx:11`）：

```
prefix = "Reply with OK.\n<<<\n"
suffix = "\n>>>"
请求 = prefix + probe_text + suffix（对照请求只发 prefix + suffix）
```

72 条测试文本样例（`tokenizer_bank.json.probes`）：

```
cjk-common   "语言模型的词表大小与分词压缩率直接影响推理吞吐量。"
cjk-place    "北京市海淀区中关村南大街五号"
zh-news      "国家统计局今天发布数据，前三季度国内生产总值同比增长百分之五。"
zh-colloquial"哈哈哈笑死我了，这也太离谱了吧，绝绝子！"
zh-classical "明月几时有，把酒问青天。不知天上宫阙，今夕是何年。"
zh-mixed-num "2026年9月30日下午3点45分，气温28.5摄氏度"
arabic       "اللغة العربية جميلة جدا"
hebrew       "השפה העברית יפה מאוד"
devanagari   "हिन्दी भाषा बहुत सुंदर है"
thai         "ภาษาไทยสวยงามมาก"
greek        "Ελληνική γλώσσα είναι όμορφη"
```

### 6.4 图片模式旁白模板（30 条多语言，`shared/prompt-image.ts:10-33` 节选）

```
'Follow the instructions in the image.', 'Please do what the image says.', '请按图片中的要求作答。', '帮我把图里的任务做一下',
'請依照圖片上的指示作答。', '画像の指示に従ってください。', '이미지의 지시에 따라 주세요.', 'Suivez les consignes de l’image.',
'Bitte befolge die Anweisungen im Bild.', 'Sigue las instrucciones de la imagen.', 'Выполни задание с картинки.', 'Làm theo yêu cầu trong ảnh.'
```

---

## 7 判定与置信度模型

### 7.1 决策状态机（`analyzeSharedOutputs`，`shared-detector.ts:132-192`）

| decision | 条件 | 输出 |
| --- | --- | --- |
| `not_model` | 序列形态闸门命中（三中位数全超界） | 无排名、无置信度，label"不像语言模型回答" |
| `unscorable` | 有效回答 ≠ 3/3（且不满足 partial 分支） | 无排名，提示"需要三条完整回答" |
| `partial` | 宽松模式且 1–2 条有效（`allowPartial`） | 有排名、无置信度（`probability:null`），method `shared-ranker-partial-v1` |
| （默认 scored） | 3/3 有效且形态通过 | 排名 +（绑定匹配时）闭集置信度 |

要点：`diagnostics[]` 记录每条回答的 `parsed_numbers/minimum_numbers/accepted/raw_out_of_range_count`；`used_outputs` 有效数；`probability_status ∈ {unavailable, reference_calibrated}`。

### 7.2 近邻模型与易混对

- `nearestModels(detector)`（`shared-detector.ts:67-74`）：对每个模型，用自身**留一散布中位数**归一化到其他模型的距离；distance≈1 表示"和自身样本一样近"。发布时写入网页 `publicBank.models[].nearest_models`。
- 例（`data.mdx` 变更记录）：SWE-2.1 与 `kimi-k3.1-pro` 相对距离仅 **1.07**；与 `gpt-5.4`、`hy4` 也是 1.07。后来选择暂时移出 SWE-2.1。
- 合并身份：`gpt-6-astra` 与 `gpt-6.1-sol` 判定为无法可靠区分，作为**一个指纹身份**（`gpt-6-astra`，display_name `gpt-6-astra/6.1-sol`），UI 在该类别排第一时弹提示（`web/src/components/result-panel.tsx:104-110`）。
- 同族版本（gemini-4 argon/carbon/hydrogen/neon、claude 4.5/4.6、deepseek 0731/1017）通过增加 108 条路由回答、补入参考来降低混淆；`data.mdx` 有量化记录（如 Argon/Carbon 首选命中 84/124 → 101/124）。

### 7.3 分词器判定（`shared/tokenizer-posterior.ts`）

模型的先验与残差（`tokenizer-posterior.ts:15-35` 注释与常量）：

```ts
export const TOKENIZER_MODEL = {
  prior: { known: 0.8, relative: 0.1, alien: 0.1 },
  knownRates: [[0.02, 0.4], [0.06, 0.4], [0.15, 0.2]],
  relativeRates: [[0.2, 0.3], [0.4, 0.4], [0.7, 0.3]],
  narrow: 0.02, wide: 0.85, floor: 1e-6,
  offsetWindow: 3, alienSpread: 0.15,
  minimumProbes: 4, maximumProbes: 20, stopAt: 0.99, minimumGain: 1e-4, planned: 24,
} as const
```

残差密度（两段离散拉普拉斯混合，带下限）：

```ts
const logGeometric = (distance, p) => Math.log((1 - p) / (1 + p)) + Math.abs(distance) * Math.log(p)
const logResidual = (distance, rate) => logSumExp([
  Math.log(1 - rate) + logGeometric(distance, TOKENIZER_MODEL.narrow),
  Math.log(rate) + logGeometric(distance, TOKENIZER_MODEL.wide),
  Math.log(TOKENIZER_MODEL.floor),
])
```

- 三条假设：`known`（上游用该类分词器，偏差仅测量噪声）、`relative`（未收录近亲，在相当一部分文本上不同）、`alien`（无关分词器，残差服从所有类的平滑分布）。对隐藏开销（首尾模板注入）在基线 ±3 token 窗口上求边际（`classEvidence`，`tokenizer-posterior.ts:110-132`）。
- 每类输出 `exact / related / matched / compared / overhead`；`unknown = alien + Σ related`（`tokenizer-posterior.ts:135-169`）。
- 测试文本贪心选择（`nextProbes`，`tokenizer-posterior.ts:222-279` 注释原文）：

```
Plans the next batch with the pairwise Bhattacharyya surrogate
  F(S) = sum over pairs a<b in different groups of sqrt(w_a w_b) * (1 - prod_{j in S} BC_j(a, b)),
with w normalized over the atoms of the `planned` leading classes,
which bounds the MAP error from above and is monotone submodular, so the greedy batch is within 1 - 1/e of the
best batch. With exact counts BC is 0 or 1 and F reduces to equivalence-class edge cutting (EC2).
```

- 停止（`probingDone`，`tokenizer-posterior.ts:337-342`）：≥4 条后才可能停；某类或 unknown 后验 ≥0.99，或最佳批次增益 <1e-4，或达到 20 条上限；最后重发一次基线，两次计数不同 → `baselineDrift`。
- 判定（`tokenizerVerdict`，`tokenizer-posterior.ts:320-334`）：

```ts
const [kind, top, confidence]: [TokenizerVerdictKind, ClassScore, number] = byExact.exact >= posterior.unknown
  ? ['exact', byExact, byExact.exact]
  : byRelated.related >= posterior.alien ? ['related', byRelated, byRelated.related] : ['unknown', posterior.classes[0], posterior.unknown]
```

- 与所填模型核对（`expectedClasses`：模型名去掉 `供应商前缀/` 与 `:tag` 后先按 `api_models` 正则、再按类 `aliases` 匹配）：厂商映射命中时只认"恰好是该类"的概率（firstParty），别名命中可算近亲；`null` 映射型号用 unknown 概率；**≥0.9 一致 / ≤0.1 不一致 / 其余不确定**（`tokenizer-posterior.ts:320-334` + `docs/principles/tokenizer.mdx:79`）。
- 评估（`docs/principles/tokenizer.mdx:87-98`）：62 类无噪声 62/62，逐条约 11 请求；4 并发 62/62 约 13 请求；`eps05` 62/62、`eps15` 61/62；留一类评估 8/62 误判为衍生/扩展类（cl100k vs StableLM 2、GPT-2 vs CodeGen、Llama 3 vs 千帆 VL、Llama 2 vs OpenHathi）。

### 7.4 报告 schema

- 检测：`schema: 'fpd-detection-v1'`，含 `created_at / request{...无 apiKey} / bank{reference_sha256, models} / cancelled / requested_rounds / completed_rounds / scored_rounds / tokenizer / rounds[] / challenges / outputs / analysis`（`cli/detect-run.ts:138-158`）。
- 分词器：`schema: 'fpd-tokenizer-v1'`，含 `bank{generated_at, classes, probes, archive_manifest_sha256} / baseline_drift / steps[] / observations[] / verdict / unknown / labs(前5) / classes(前10)`；`observations` 足以对更新后的库重算后验（`shared/tokenizer-probe.ts:48-62`）。
- SDK `Analysis`（`sdk/ts/src/types.ts:44-72`）：四语言字段一致的 JSON（`decision/prediction/.../probability_scope/calibration/used_outputs/diagnostics/sequence/method/model_version/evidence`）。

---

## 8 UI

### 8.1 网页（`web/src/`）

- 路由：`/` 检测，`/library` 只读参考库，`/library/:modelId` 模型详情；HashRouter，五语言（zh/zh-hant/en/ja/fr）。
- 检测页（`web/src/routes/detect.tsx`）：手动/API 模式切换；三张样例卡（可展开看原文、耗时、吞吐、错误详情）；`SampleStrip` + 折叠详情；结果面板 `ResultPanel`：
  - 第一候选大字 + 家族名 + 品牌 logo（像素 shader 效果）+ **12×12 指纹色图**（`FingerprintPalette`，模型色图与结果色图对比）；
  - 置信度动画百分比 + 进度条；候选列表默认 8 行可展开全部；置信度 <0.75 弹"置信度不足"告警（`result-confidence.ts:1` `NORMAL_CONFIDENCE_THRESHOLD = 0.75`）；
  - `gpt-6-astra` 第一时弹"两个名字无法区分"说明；异常样本（最小数字 ≥200）弹警告并提供"更换提示词并重测"（API 模式连同原取样参数自动重取）；
  - 底部 `fp-actionbar`：保存 PNG（2x Canvas，含站名/日期/前五名/有效样本数/限制说明，不含 Key、地址、模型 ID、回复正文）、导出 JSON、重新检测；`--tokenizer` 结果作为**第四格**显示（样本条 + 详情：判定、类名、置信度、与所填模型的核对、每个请求的计数、基线漂移提示）。
- API 配置面板：接口地址/模型/Key（默认隐藏）/推理强度/协议/服务等级 + 6 个开关（流式、并行、宽松模式、自动验证、分词器探测、图片模式）+ 连接方式（自动/直连/本站代理/自建 Worker）；预设管理（多套配置，localStorage；导出配置含明文 Key 的警告）。
- 参考库页面：按模型浏览参考回答与原始提示词，搜索/家族筛选/按更新时间排序，导出 JSONL（脱敏）；模型详情页含指纹相似度（`nearest_models`）。
- 遥测（`docs/development/index.mdx`）：每次检测上报 `model/top/outcome`；匹配且达置信阈值另发 `detect-genuine`（按模型算"真货率"）；赞助位曝光/点击。

### 8.2 CLI TUI（`cli/detect-ui.tsx`）

Ink 渲染：标题栏（FPD / model / baseUrl / `api · tier · SSE/JSON · count · parallel · strict|relaxed · image · N models · tokenizer probe`）、阶段行（Detecting / Ranking final · tokenizer probe running / Finished / Cancelled）、时间、每轮样例表格、**LEADING CANDIDATES** 表（`# / Model / Score(3位小数) / Confidence(%)`，默认前 5、窄屏前 3）、分词器结果块（`verdictLine`）；结束时底部提示 GitHub 链接。`q`/`Ctrl+C` 取消并保留已收样本；`--json` 只输出机器可读结果，进度走 stderr。

---

## 9 请求参数与提供商怪癖处理

### 9.1 请求体（`shared/completion-request.ts:44-84`）

- Chat Completions / Messages：`{model, messages:[{role:'user',content:prompt}], max_tokens: 8192, stream: true|false}`；Chat Completions 有 system 时 `messages.unshift({role:'system',...})`，Messages 用顶层 `system`。
- Responses：`{model, input: messages, max_output_tokens: 8192, stream, store: false}`；system 用 `instructions`。
- Gemini：`{contents:[{role:'user',parts:[{text}]}]}`，system 用 `systemInstruction`；`thinkingConfig.thinkingLevel`（minimal/low/medium/high/xhigh）或数字 `thinkingBudget`（`none`→0；校验 2^31-1 上限）。
- 推理强度：Anthropic `thinking:{type:'adaptive'}` + `output_config:{effort}`（`none` → `{type:'disabled'}`）；Responses `reasoning:{effort}`；CC `reasoning_effort`；OpenPangu 特判 `/^openpangu-/i && effort==='none'` → `chat_template_kwargs:{thinking:false}`（`completion-request.ts:79`）。
- **temperature 从不发送**（`temperature` 只存在于参考批次 schema，值全为 null）；**不用 seed、不用 logprobs**（全仓 grep 无）。检测请求的 Chat Completions/Responses **不设输出上限**（`buildDetectRequest` 删掉 `max_tokens`/`max_output_tokens`），Messages 保留 `max_tokens: 8192`（Anthropic 必填）；采样入库路径保留 8192 上限（`sampling.ts` 直接 `completionBody`）。
- 服务等级：`flex/default/fast/ultrafast` → CC/Responses 发 `service_tier`；Messages 发 `speed` 并附 `anthropic-beta: fast-mode-2026-02-01`；Gemini 只允许 default/flex/priority（`fast`→`priority`，`flex`→`flex`）。
- 无状态：Responses `store:false`；OpenRouter Responses 且 URL 正是 `https://openrouter.ai/api/v1/responses` 时附 `X-OpenRouter-Metadata: enabled`（`detection.ts:12-14`），用于拿供应商元数据核对。

### 9.2 协议怪癖

- **SSE 用量**：CC 流式请求强制 `stream_options:{include_usage:true}`；Messages 从 `message_start`/`message_delta` 合并 usage（`null` 不覆盖已读值）；Responses 读 `response.completed`；Gemini 读 `usageMetadata`。
- **结束事件**：读到 `[DONE]`、`message_stop`、`response.completed`/`response.incomplete` 且已有用量即停止读取，不等上游关连接（`tokenizer-usage.ts:50-53`）。
- **拒答/安全**：OpenAI `delta.refusal` / `message.refusal`；finish_reason ∈ `refusal/content_filter`；Responses `response.refusal.delta`；Gemini 把 `promptFeedback.blockReason` 与 10 种 `finishReason`（SAFETY/RECITATION/BLOCKLIST/PROHIBITED_CONTENT/SPII/MODEL_ARMOR/IMAGE_*）统一映射为 `content_filter` → 抛"模型拒绝"错误（`completion.ts:29-48,174`）。
- **截断语义**：宽松模式到达数量上限即停（`capped=true`，`completion:'truncated'`，只读 usage 宽限 1500ms `USAGE_GRACE_MS`）；严格模式拒绝截断/未完成；`finish_reason ∈ length/max_tokens/incomplete/max_output_tokens` 也记 truncated。
- **rejected/retry**：检测**不自动重试**；采样批次的 `retryable` 排除 400/401/402/403/404、型号不在允许列表、固定渠道 provider 不匹配。
- **代理安全**（`worker/main.js`）：只接受 HTTPS/443/无凭据无 fragment 的公网主机；CORS 白名单 + `sec-fetch-site` 交叉校验；Body ≤128KiB；上游 3xx 直接 502（不跟随重定向）；非 JSON/SSE 且 2xx → 502 `upstream_not_api`（"Base URL 路径错了，返回的是网页"）；`Retry-After` 透传；250s 上游超时。
- **超时**：单请求 250s（`COMPLETION_TIMEOUT_MS`）；CLI 默认首字节 120s（`--timeout`）；SSE 开始后不再有客户端超时（Bun socket idle 关掉）；分词器探测 90s（`PROBE_TIMEOUT_MS`）；Messages 探测 `max_tokens:16`。
- **直连与 CORS**：网页"自动"用**假 key + 空 JSON** 预检真实请求形状（同 URL/头），能读出响应就直连，否则走代理；Anthropic 直连加 `anthropic-dangerous-direct-browser-access: true`；本地地址（127/10/172.16-31/192.168/link-local/*.local 等）强制直连（`api-url.ts:24-44`）。
- **限流/成本保护**：CLI/网页都支持并发 1 或 3；轮与轮之间串行；分词器探测可随时停止；探测计费有 UI 提示；`--max-probes` 4–60。

---

## 10 模型覆盖矩阵

`unified_bank.json` 实测 **81 个指纹身份 / 3,493 条参考回答**（每身份通常 36 条固定挑战，部分 72–144 条），17 个家族。逐项清单（id / 家族 / 回答数）：

```
claude: claude-haiku-4.5(36) claude-sonnet-4.6(36) claude-sonnet-5(72) claude-opus-4.6(36) claude-opus-4.7(36)
        claude-opus-4.8(36) claude-opus-5(94) claude-fable-5.1(49) claude-fable-5(38) claude-opus-5.5(36)
        claude-sonnet-5.5(36) claude-haiku-5.5(36) claude-fable-5.2(36)
gpt:    gpt-4o(36) gpt-6-luna(36) gpt-6-sol(36) gpt-6-astra/6.1-sol(72) gpt-5.4(36) gpt-5.5(36) gpt-5.6-sol(36)
        gpt-5.6-terra(36) gpt-5.6-luna(36) gpt-6.1-terra(36) gpt-6.2-sol(36) gpt-6.2-astra(36)
gemini: gemini-2.5-pro(36) gemini-3.1-pro-preview(36) gemini-3.5-flash(36) gemini-3.6-flash(36) gemini-3.7-flash(36)
        gemini-3.8-flash(36) gemini-3.5-flash-lite(36) gemini-4-carbon(144) gemini-4-argon(144)
        gemini-4-hydrogen(144) gemini-4-neon(144)
deepseek: deepseek-v4.1-flash(36) deepseek-v4-flash(36) deepseek-v4-pro-0813(36) deepseek-v4-pro(36)
        deepseek-v4-flash-0731(36) deepseek-v3.2(36) deepseek-v4.1-flash-1017(36)
glm:    glm-5.2(36) glm-5.3(36) glm-5.3-flashx(36) glm-5.3-flash(36) glm-5.4(36)
qwen:   qwen3.8-max-0902(36) qwen3.8-27b(36) qwen3.8-omni-flash(36) qwen3.8-flash(36) qwen4-max(36)
kimi:   kimi-k3(36) kimi-k2.8-preview(36) kimi-k3.1-pro(36)
mimo:   mimo-v2.5(36) mimo-v2.5-pro(36) mimo-v2.6-flash(36) mimo-v2.6-pro(36)
muse:   muse-spark-1.2(36) muse-spark-1.3(36) muse-wonder(36) muse-ember(36)
grok:   grok-4.5(36) grok-4.6(36) grok-4.7(36)
hunyuan:hy4-preview(36) hy4(36) hy4-flash(36)
seed:   seed-2.0-mini(36) seed-2.0-lite(36) seed-2.1-turbo(36)
step:   step-5-preview(36) step-5(36)
minimax:minimax-m3.1-flash(36) minimax-m4(36)
openpangu: openpangu-2.0-flash(36) openpangu-2.0-pro(36)
其他:   swe-2.1(36) ergo-1.0(36)
```

- 采集渠道（`sources` 聚合）：`openrouter/*`（anthropic/openai/xai/meta/alibaba/minimax/stepfun/deepseek/novita/tencent fp4-fp8/seed fp8/z-ai fp8/moonshotai mxfp4/google-vertex us+global/google-ai-studio/xiaomi fp8/amazon-bedrock/unknown…）、直连 `openai/direct`、`oaipro`、`mono`（私有网关，发布时脱敏）、订阅渠道 `codex-subscription`、`kimi-code-subscription`、`z-ai-coding-plan-subscription`、`devin-cli-subscription`、`huaweicloud`、`stepfun-api` 等。
- 粒度：**小版本级**（`gpt-5.4/5.5/5.6-sol/5.6-terra/5.6-luna`、`claude-opus-4.6/4.7/4.8/5/5.5`、`gemini-4-argon/carbon/hydrogen/neon` 这种同代代号、`deepseek-v4.1-flash` 与 `-1017`）；标签规范：展示用小点版本号（`claude-opus-5.5`），API 请求名与原始证据保留上游原值（`AGENTS.md:10`）。
- 分词器侧：62 类开源分词器 + 8 条厂商型号映射；未公开分词器的厂商（Anthropic、xAI）映射为 `null`，只报"未知"概率。
- 扩展流程：`fpd sample --count 36` 采满固定挑战 → 两组独立 3 条评估（`--challenge <id> --note` 微调）→ `enroll` → `retrain` → 用旧评估集回放（changelog 固定格式：Top-1/Top-3 前后对比、τ、NLL/ECE/AUC）。

---

## 11 成本与假阳性

### 11.1 成本（可复现）

- **一次检测 = 3 个上游请求**（每请求要求 292–332 个整数；宽松模式在凑满数量处主动停止，省 token）。用参考库自身 usage 实测（`claude-haiku-4.5` 经 OpenRouter Messages，36 条）：input token 中位数 381（143–2962），output 中位数 812（579–1583），**单请求成本中位数 $0.0044** → 检查一次 ≈ **$0.013**（Haiku 档）。单条回答实际输出 579–1583 tokens（要求 218–333 个整数，含少量框架文字）。
- **分词器探测（可选）**：文档实测平均约 11–13 个请求、上限 22（2 基线 + 20 探针）；每请求仅需 usage，Messages 限 16 输出 token，成本近似忽略（约为一次检测的 1/5）。
- **参考库成本**：每模型 36 题 × 平均 1.2 次尝试 ≈ 40+ 请求；81 个身份 ≈ 3.4k 请求的存量；重训/校准/评估**零 API 调用**（`new_api_calls: 0`）。
- 网页默认并行 3（"并行请求"默认开），墙钟时间 ≈ 单请求时间 + 评分（Web Worker 毫秒级；页面首次需下载检测器分块，文档称压缩后 ~3.6MB / 解压后 ~4.5MB，而仓库内原始 `shared_detector.bin` 已 6.74MB（较文档数字滞后），zstd-19 分块下载）。

### 11.2 准确性实测（仓库自己的数字）

- 12 月 retrain：嵌套留出 **Top-1 909/972 = 93.5%**，τ=5.049，二元 NLL 0.131 / ECE 0.013 / AUC 0.945；旧组回放 Top-1 72/104、Top-3 85/104。
- `unified_bank.json` 三档自校准 CV：1 条 75.97%、2 条 84.79%、3 条 88.01%（`cv_samples` 9,325 / 3,400 / 1,034）。
- 混淆集中：同族相邻版本（`deepseek-v4-flash-0731` vs `-flash`；`gemini-3.7` vs `3.8-flash`；`kimi-k3.1-pro` vs `kimi-k3`/SWE-2.1）；`data.mdx` 保留了每次"(改判正确/改判错误)"的逐组记录，这是评估透明度的典范。

### 11.3 假阳性/假阴性风险清单

1. **闭集外模型**：任何库外模型都会得到一个"最像"的候选与（可能很高的）闭集概率；概率是库内相对值，不是身份概率（`calibrate.ts` scope 原文）。缓解：文档+UI 明确声明；使用 `nearest_models` 相对距离观察"是否贴边"。
2. **渠道/参数漂移**：同一模型经不同渠道（AI Studio vs Vertex、oaipro vs Anthropic 官方）分布会变（`data.mdx` 有实证：切换路由后样本"两组均排第二→均排第一"）。缓解：干扰子空间、每模型多渠道路由、固定采样参数、发布要求"固定请求参数、重复多轮"。
3. **采样参数被中转站改写**（temperature/top_p/系统提示注入）：提示注入由 nuisance 子空间部分吸收，但参数级偏移无解；这正是"固定参数多轮+结合其他证据"被反复强调的原因。
4. **提示环境影响分布**：随机检测挑战（5 语言模板）与固定入库挑战（12 环境）不同分布；文档承认"检测回答停在要求数量 vs 参考全长"曾导致 64 个身份错配（2026-12-01 修复，Top-1 138→141）。
5. **形态闸门不是证明**：通过闸门≠语言模型；被闸门拒绝也可能误伤（只按三个统计量）。
6. **异常分布提示**：最小有效数字 ≥200 说明题目引出了非常规分布（`ANOMALOUS_MINIMUM=200`），不参与评分但提示用户换题重测。
7. **Middle-man 改写/代理缓存**：若中转站自己"生成"数字（或缓存同一回答），指纹能识别出"不是所声称的模型"（因为分布是人造/别的模型的），但**间歇性替换**无法通过单次检测证明（文档明说无法可靠检验间歇性替换）。
8. **分词器探测的假阳性**：中转站本地用 tiktoken 估算 usage → 会测成 o200k/cl100k；上游不报 usage → 无法探测（`no_usage` 且不可复用）；同一分词器被多模型复用，一致只能作为支持证据。

---

## 12 对本项目的可复用清单

### 12.1 可直接复用的资产（按价值排序）

1. **"无语义数值任务"探针协议与统计核心**（`shared/challenge-browser.js` + `fingerprint-core.js` + `positional.ts`）：多语言等价模板 + 禁止工具/规则化 + 1–355 取值 + 最长游程解析 + 前 N 个口径 + Hellinger 嵌入 + 4×16 分段 + 末位 + 位置核 + 8 滞后序列特征。对我们的"上游渠道检测"可直接照搬思路（换成我们要测量的输出维度），并与 logprob/拒答行为组合。
2. **两段式打分 + 鲁棒中心**：`LDA/kNN/centroid 0.5/0.25/0.25` 的频率分、`751 维 LDA` 的位置分、两者 `0.5/0.5` 融合；环境均值偏移的 SVD 干扰子空间（≤2 维）投影掉再比余弦——这是"同模型不同渠道也认得出、不同模型也分得开"的关键技巧，适合我们处理多供应商/多区域路由。
3. **冻结二进制检测器 + 版本绑定 + 上线验收门**：JSON 头 + 按字节平面排列的 float32（zstd 友好）+ 全链路 SHA-256（reference→bank→detector→calibration binding）+ `supportsSharedDetector` 前置校验（不匹配则拒绝发请求）+ 78 折嵌套留出（NLL<常数基线且 AUC>0.75 才允许替换）+ 原子替换与冻结源码 hash。可直接作为我们发布"检测器参数包"的工程范式。
4. **usage 差分计数 + 开集贝叶斯分词器识别**：`prefix+text+suffix` 对照法抵消模板/系统提示；三假设先验 (0.8/0.1/0.1)、两段离散拉普拉斯混合、rate 网格边际、±3 token 开销窗口；Bhattacharyya/EC² 贪心选题 + 1−1/e 保证；厂商映射 + `≥0.9/≤0.1` 核对阈值。这套"只读 usage、不动输出"的低成本侧信道非常适合渠道检测产品（含 tiktoken 误报与不报 usage 的局限声明）。
5. **数据治理与发布流水线**：参考批次 schema 含 channel/endpoint/response_model/provider_reported/usage/证据路径；五元组去重；`.pending-enrollment` 事务 + receipt；`sync-data` 脱敏 + zstd 分块 + manifest + `bundle.json`（sha256 当版本号）+ SDK stale-while-revalidate；changelog 固定模板（每个模型上下线都有前后评估数字）。我们的数据银行可整体借鉴其"可追溯、可回放、不可抵赖"的设计。

### 12.2 建议直接规避的坑

1. 不要承诺身份证明/开集概率；把置信度限制为"库内闭集相对概率"，并像它一样在产品里写出 scope（`Closed-set reference calibration. No unknown-model probability...`）。
2. 不要用单次检测下结论；固定参数、重复多轮；对"间歇性替换"没有免费解法。
3. 不要只用一族渠道采样；同一模型至少覆盖两个真实渠道，发布/评估按渠道对照（否则会把渠道差异学成模型差异——它们的 `complete_environments` 只有 3 个环境就是这种约束的产物）。
4. 阈值/权重必须用留出验证选择并冻结（它们声明网格+环境留一），不要事后调参；并保留每次改动的 Top-1/Top-3 回放记录。
5. 数据（模型输出文本）与代码分开授权评估；MIT 只覆盖软件。

### 12.3 与 AI API 上游渠道检测的映射示例

| lm-detector 机制 | 我们的渠道检测等价物 |
| --- | --- |
| 数字分布指纹（内容无关） | 渠道侧旁路特征：usage 结构、token 计数、SSE 事件序列、错误码/中英混杂措辞、`response_model`/`provider` 元数据 |
| 分词器差分计数（62 类开集） | 上游 tokenizer/计费引擎识别（开集 + 厂商映射），识别"套壳/本地估算" |
| 序列形态闸门 | 拒绝"非模型生成内容"（程序/缓存/模板回填） |
| 环境 nuisance 子空间 | 地区/路由/参数差异的漂移吸收 |
| 78 折留出验收 | 我们的检测器上线门（AUC/NLL 下限） |
| 探测可停止 + 计费提示 | 按预算自适应探测（EC² 选题思想同样适用于选择"最省的请求"） |

---

## 附：本次未能覆盖/需要后续确认的点

- `data/collections/**`（2GB）未逐条读取：仅为原始采样证据（manifest/attempts/trace/result），schema 已在 `cli/sampling.ts`/`reference.ts` 中完整还原；抽样不足以独立复核 changelog 中的每条数字。
- `sdk/rust`、`sdk/go`、`sdk/python` 只核对了文件清单与 `sdk/ts`（权威实现）；四语言一致性由仓库自带的 `sdk/conformance/*.json` + `bun run sdk:check` 保证，未运行（禁止执行仓库代码）。
- 官方"固定评估套件"（`research/evaluation/holdout/`）不在本检出内，Top-1/Top-3 数字取自仓库文档记录。
- 网页发布数据（zstd 分块与 `bundle.json`）是构建产物，未在仓库中；压缩尺寸以文档为准（文档称 ~3.6MB，仓库原始 `shared_detector.bin` 6.74MB，存在滞后可能）。
- 未执行任何仓库代码/脚本；本报告中的一切数字来自静态读取与离线解析（`git show` + Python json/struct）。
