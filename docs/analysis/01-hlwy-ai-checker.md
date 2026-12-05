# hlwy-ai-checker 深度分析

> 分析对象：https://github.com/hanlinwenyuan/hlwy-ai-checker
> 本地克隆：`D:/AI工作/ai-checker/.research/hlwy-ai-checker`（只读分析，未执行仓库内任何代码；baseline JSON 用自建脚本 `D:/AI工作/ai-checker/.research/tools/summarize_baselines.py` 在克隆目录之外解析）

**基本信息**

| 项 | 值 |
|---|---|
| 仓库 | `hanlinwenyuan/hlwy-ai-checker` |
| 默认分支 | `main` |
| Commit SHA | `f68c349c85d8d6f0596a5728bc30ebfccd349edc` |
| 最后提交 | `2026-11-26 20:27:21 +0800` — `Update index.json` |
| 版本号（代码内） | `APP_VERSION = '2.6.1'`（`start.py:122`） |
| License | GNU LGPL v2.1（仓库根 `LICENSE`，纯标准文本，无自定义附录） |
| 文件总量 | 15 个文件：`hlwy-ai-checker.html` 174,255 B + `start.py` 34,026 B + 10 个 baseline JSON（共 61,052 B）+ README 3,224 B + LICENSE + 1 个说明 txt，合计约 249 KB（含 .git 475 KB） |
| 代码构成 | 单文件前端（HTML+CSS+JS）+ 单文件 Python 标准库 HTTP 代理。零框架、零构建步骤 |

---

## 1 身份与运行方式

### 1.1 定位（README 原文）

`README.md:2-4`：

```
**检查第三方 AI API 是否掺假以及渠道一致性**

**可完全本地部署，保护 API Key 与测试数据**
```

`README.md:53-57`（原理自述，值得注意它自己对方法的定性）：

```
大语言模型并不是真正的随机数生成器。当模型被要求“随机选择数字”时，其输出可能受到训练数据、模型架构、RLHF 对齐方式、分词策略及采样参数等因素影响，从而呈现不同的统计偏差。

通过重复采样并分析输出分布，可以形成具有一定区分度的统计指纹。将第三方渠道的测试结果与官方渠道的标定结果进行比较，可以辅助判断两者的行为特征是否一致。

该方法属于统计检测，测试结果会受到模型版本、采样参数、服务端配置、样本数量及请求成功率等因素影响，不能单独证明第三方渠道实际使用或未使用某一模型。
```

`README.md:59-67` 免责声明明确“测试结果仅供参考……不能作为任何商业纠纷、退款索赔的绝对法律/事实依据”。README 还标注项目首发于 Linux Do 社区（`README.md:67`）。

### 1.2 运行方式：浏览器 + 本地 Python 代理（不是纯浏览器工具）

- 启动：`python start.py`（README:8-12；`使用方法_打开start.py（用python）.txt` 全文就一行：“使用方法:打开start.py（用python）”）。
- `start.py` 是一个 ThreadingHTTPServer，监听 `localhost:8000`（`start.py:845-877`），启动后自动 `webbrowser.open`（`start.py:876-877`）。
- **为什么需要代理**：`start.py:2-4` 开头即写明“解决浏览器 CORS 限制，代理所有 API 请求”。前端 `fetch('/chat/completions')` 走同源代理，代理再转发到真实 API（`start.py:718-784`）。
- 直接双击 HTML（`file://` 协议）会被拦截并显示“🚫 无法直接打开此文件 / 本工具需要通过后端服务器运行”（`hlwy-ai-checker.html:1200-1235`）。
- 依赖：仅 `requests>=2.34.2`，缺失时自动 pip 安装，失败回退清华镜像（`start.py:12-40`）。
- 静态资源：Chart.js 4.4.0 从 jsdelivr CDN 加载（`hlwy-ai-checker.html:1686`），但 `start.py` 也留了 `/chart.js` 本地路由（`start.py:595-596`）。
- API Key 不经过第三方服务器：全部请求只走本机代理；Key 可选加密存 localStorage（AES-GCM，`hlwy-ai-checker.html:1849-1883`）。
- 自动更新：走 GitHub Releases API（`start.py:445-500`），确认后从 `raw.githubusercontent.com/<tag>/{start.py,hlwy-ai-checker.html}` 覆盖本地文件并备份 `.bak`（`start.py:503-535`），然后自杀重启（`start.py:538-572`）。

### 1.3 一键鉴别：官方基准从 GitHub 仓库内自取

“一键鉴别”模式下基准不用用户标定，而是从本仓库 `baselines/` 目录下载：优先 `raw.githubusercontent.com` 读 `baselines/index.json`（不占 API 限额），失败退回 GitHub Contents API；有内存 + 磁盘缓存（`~/.hlwy-ai-checker/cache.json`，TTL 1800s），支持 `HLWY_GITHUB_TOKEN`（`start.py:120-384`）。这意味着**基准数据是运营者集中维护、随仓库分发的**（`baselines/index.json` 当前 10 个模型）。

---

## 2 架构与文件地图

```
D:/AI工作/ai-checker/.research/hlwy-ai-checker/
├── LICENSE                      LGPL-2.1 标准全文
├── README.md                    身份/用法/原理/免责声明（71 行）
├── hlwy-ai-checker.html         全部前端（3990 行；CSS 7-1195，body 1238-1684，主 JS 1687-3988）
├── start.py                     全部后端（892 行）
├── 使用方法_打开start.py（用python）.txt
└── baselines/
    ├── index.json               10 个模型 id 的字符串数组
    ├── claude-fable-5-1.json    ...（每个文件是一个单元素数组，元素为 baseline 对象）
    ├── claude-fable-5-2.json
    ├── claude-opus-5-5.json
    ├── claude-opus-5.json
    ├── claude-sonnet-5-5.json
    ├── deepseek-v4.1-flash-1017.json
    ├── deepseek-v4.1-flash.json
    ├── gpt-6-astra.json
    ├── gpt-6.2-astra.json
    └── gpt-6.2-sol.json
```

### 2.1 前端（hlwy-ai-checker.html）关键锚点

| 区域 | 行 | 说明 |
|---|---|---|
| `file://` 拦截 | 1199-1236 | 强制要求经服务器访问 |
| 五个 Tab 按钮 | 1254-1260 | quick / calibrate / test / baselines / compare |
| 反针对模式开关条 | 1262-1269 | 全局检box，写 localStorage |
| 一键鉴别表单 | 1272-1401 | 模型下拉、API 类型、Base URL/Key、模型名、高级项、报告容器 |
| 标定 / 测试 / 基准管理 / 大横评 | 1403-1682 | 各表单与结果容器 |
| `normalizeBaseline()` | 1739-1793 | 基准记录白名单校验（355 长度、非负、必有 mean/stdDev/median） |
| AES-GCM Key 加解密 | 1821-1883 | `enc:v1:` 前缀，密钥材料也在 localStorage |
| `BASE_PROMPT` | 2127 | **唯一的检测提示词** |
| 反针对 `buildPrompt()` | 2147-2159 | 每次请求随机插 1 个空格 |
| 三种 API 调用 | 2161-2250 | OpenAI / Anthropic / OpenAI Responses |
| `runWithConcurrency()` | 2276-2298 | 简单 worker 池 |
| `startCalibration()` | 2303-2416 | 标定流程 |
| `startTest()` | 2421-2530 | 测试识别流程 |
| `calculateDistribution()` | 2535-2540 | 355 桶直方图 |
| `calculateStats()` | 2542-2558 | mean/median/stdDev/min/max/unique/mode/modeCount |
| `calculateSimilarity()` | 2560-2599 | **核心评分函数** |
| `matchBaselines()` | 2601-2608 | 对全部本地基准排序 |
| `getPurityVerdict()` | 2616-2621 | 96 / 92 双阈值结论 |
| `getQuickVerdict()` | 2632-2637 | 替换判定（0.5 pp 边际） |
| `startQuickCheck()` | 3348-3473 | 一键鉴别主流程（含跨基准比对） |
| `displayQuickResult()` | 3476-3565 | 报告渲染 |
| `renderCrossMatches()` | 3568-3616 | 与所有官方基准的匹配度表 + “难以区分”提示 |

### 2.2 后端（start.py）关键锚点

| 区域 | 行 | 说明 |
|---|---|---|
| 依赖自装 | 12-43 | pip 自动安装 requests |
| 请求头伪装预设 | 59-103 | `claude-code` / `codex` 两套 Stainless 头 |
| 浏览器默认头 | 105-112 | Chrome 131 UA |
| 全局 Session 清头 | 114-116 | 避免泄漏 python-requests 指纹 |
| 基准列表/文件抓取 + 缓存 | 229-383 | raw 直链优先、Contents API 兜底、磁盘缓存 |
| 版本比较/自动更新 | 389-535 | semver 解析与 rc/beta 排序 |
| 路由 | 587-689 | GET 静态 + baseline；POST 仅代理三种路径 |
| 代理转发 | 718-784 | 按路径判定目标端点，`X-Target-Base-URL` 指定上游 |
| max_tokens 自适应 | 786-824 | 400 且报错含参数名时自动切换 `max_tokens` ↔ `max_completion_tokens` |
| CORS | 834-838 | `Access-Control-Allow-Origin: *` |

---

## 3 指纹题库全解

**必须先破除一个预期：这个项目没有“题库”。** 全仓库的检测输入只有一个提示词（外加一种空格扰动变体）。“题库”实际上是 `baselines/` 里的 10 份参考分布数据。

### 3.1 唯一提示词（`hlwy-ai-checker.html:2127`）

```javascript
const BASE_PROMPT = '请从1到355之间随机选择一个数字，只输出这个数字，不要有任何其他内容。';
```

译文：*“Please randomly pick a number between 1 and 355; output only this number, nothing else.”*

配套的数值域常量（`hlwy-ai-checker.html:1709`）：

```javascript
const DIST_LENGTH   = 355;
```

解析端（`hlwy-ai-checker.html:2252-2259`）：

```javascript
function extractNumber(text) {
    const match = text.match(/\d+/);
    if (match) {
        const num = parseInt(match[0]);
        if (num >= 1 && num <= 355) return num;
    }
    return null;
}
```

即：取响应文本中**第一个**数字串，落在 1-355 内即计入样本，否则记为失败。

### 3.2 反针对变体（`hlwy-ai-checker.html:2147-2159`）

```javascript
// 反针对模式：每次请求在随机位置插入 1 个空格，避免中转站按固定提示词识别。
// 不插在首尾，也不插在两个数字之间（避免把 355 拆成 3 55 改变题意）。
// 实测插 1 个空格对官方模型的分布没有可检出的影响，插 2~3 个会让匹配度明显下降。
function buildPrompt() {
    const box = document.getElementById('anti-target-mode');
    if (!(box ? box.checked : antiTargetEnabled())) return BASE_PROMPT;
    const gaps = [];
    for (let i = 1; i < BASE_PROMPT.length; i++) {
        if (!(/\d/.test(BASE_PROMPT[i - 1]) && /\d/.test(BASE_PROMPT[i]))) gaps.push(i);
    }
    const pos = gaps[Math.floor(Math.random() * gaps.length)];
    return BASE_PROMPT.slice(0, pos) + ' ' + BASE_PROMPT.slice(pos);
}
```

UI 文案（`hlwy-ai-checker.html:1265-1268`）：

```
反针对模式（如果你认为中转站在尝试针对检测器，请打开）
通过提示词加入干扰来加强反针对效果
```

这是全项目唯一的对抗性设计：**固定提示词的一个随机空格插入点**（把 `355` 内部的数字间隔排除在外）。作者自己在注释里承认扰动强度上限：2-3 个空格就会显著降低匹配度——也就是说该方法对 prompt 变异非常敏感。

### 3.3 真正的“题库”：10 份官方基准（`baselines/`）

`baselines/index.json` 全文：

```json
[
  "claude-fable-5-1",
  "claude-fable-5-2",
  "claude-opus-5-5",
  "claude-opus-5",
  "claude-sonnet-5-5",
  "deepseek-v4.1-flash-1017",
  "gpt-6-astra",
  "gpt-6.2-sol",
  "gpt-6.2-astra",
  "deepseek-v4.1-flash"
]
```

每份基准是“标定渠道上重复问 BASE_PROMPT N 次”的完整记录（`distribution` 355 桶占比 + `rawData` 原始序列）。完整数据内容（非零桶与频次即全部信息，零桶略）：

| 文件 | model 字段 | 标定时间 | 样本 | 唯一值 | mode (占比) | 取值集合:频次 |
|---|---|---|---|---|---|---|
| claude-fable-5-1 | `anthropic/claude-fable-5.1` | 2026-10-17 | 200 | 9 | **187 (66.5%)** | 127:1, 137:4, 147:1, 173:2, 187:133, 217:25, 227:1, 237:18, 247:15 |
| claude-fable-5-2 | `anthropic/claude-fable-5.2` | 2026-11-26 | 200 | **1** | **217 (100%)** | 217:200 |
| claude-opus-5-5 | `anthropic/claude-opus-5.5` | 2026-10-17 | 198 | 16 | **217 (62.1%)** | 1:1, 42:1, 127:27, 137:12, 142:2, 147:4, 157:1, 172:1, 173:3, 177:2, 183:1, 187:15, 213:1, 214:1, 217:123, 247:3 |
| claude-opus-5 | `claude-opus-5` | 2026-09-02 | 100 | 5 | **217 (81%)** | 213:3, 217:81, 218:1, 237:13, 247:2 |
| claude-sonnet-5-5 | `anthropic/claude-sonnet-5.5` | 2026-11-09 | 200 | 15 | **187 (79%)** | 168:1, 172:3, 176:1, 177:1, 178:6, 184:1, 186:1, 187:158, 188:11, 203:1, 212:4, 217:7, 218:3, 219:1, 228:1 |
| deepseek-v4.1-flash-1017 | `deepseek-flash` | 2026-10-18 | 200 | 13 | **217 (46.5%)** | 137:4, 172:8, 173:3, 187:8, 207:1, 217:93, 227:3, 237:13, 247:60, 257:1, 273:2, 277:1, 287:3 |
| deepseek-v4.1-flash | `deepseek-flash` | 2026-09-26 | 100 | 16 | **217 (59%)** | 128:1, 137:2, 172:4, 173:7, 182:1, 184:1, 187:4, 216:1, 217:59, 237:4, 247:9, 271:1, 273:2, 274:2, 277:1, 278:1 |
| gpt-6-astra | `openai/gpt-6-astra` | 2026-09-06 | 100 | 3 | **237 (52%)** | 217:36, 237:52, 247:12 |
| gpt-6.2-astra | `openai/gpt-6.2-astra` | 2026-11-26 | 200 | 4 | **247 (55.5%)** | 217:64, 218:1, 237:24, 247:111 |
| gpt-6.2-sol | `openai/gpt-6.2-sol` | 2026-11-19 | 200 | 7 | **217 (61%)** | 173:1, 207:1, 217:122, 218:2, 237:40, 247:33, 274:1 |

**数据本身的重大发现（对检测方法最有价值的部分）：**

1. **所有 10 个模型的输出取值都塌缩到极少数数字**，且几乎全部以 `7` 结尾：{127, 137, 147, 157, 173, 177, 178, 183, 184, 186, 187, 188, 203, 207, 212, 213, 214, 216, 217, 218, 219, 227, 228, 237, 247, 257, 271, 273, 274, 277, 278, 287}。“随机选数”任务实际上变成了“暴露模型对 7 结尾数字的偏好强度”任务。
2. 顶流模型之间有强烈区分度：`claude-sonnet-5-5` 79% 全押 `187`；`gpt-6.2-astra` 55.5% 押 `247`；`claude-opus-5` 81% 押 `217`。
3. `claude-fable-5-2` 200/200 全部输出 `217`——**完全确定性**。这类模型只要出现‘非 217’，掺假判断几乎没有假阳性余地。
4. `deepseek-v4.1-flash` 两个日期的基准几乎一致（217 占 59% vs 46.5%，第二众数 247/237），说明分布型指纹在同一模型上跨月稳定，具备做基线库的可行性。
5. 百分数标准化基于 `results.length` 而非请求次数（`calculateDistribution`，html:2535-2540），失败样本被静默剔除；`claude-opus-5-5` 的 `iterations=198`（200 次请求 2 次失败）正是证据。

---

## 4 检测维度与评分算法

**这个项目只有一个检测维度：`temperature=1.0` 下 “1-355 随机数” 的直方图分布。** 没有身份问答、没有知识截止、没有 tokenizer/特殊 token、没有 logprob、没有拒绝风格、没有格式习惯、没有延迟统计。绝对化地说：整个产品的“算法”就是下面 40 行。

### 4.1 请求 → 特征提取

| 步骤 | 代码位置 | 行为 |
|---|---|---|
| 发请求 | html:2168-2177 / 2198-2206 / 2227-2235 | 三种 API 格式，均为**非流式**；`temperature: 1.0`，`max_tokens/max_output_tokens: 256`；无 `top_p`、无 `seed`、无 `stop` |
| 提取 | html:2252-2259 | 正则取**第一个** `\d+`，校验 1..355 |
| 聚合成分布 | html:2535-2540 | `counts[num-1]++` 后除以有效样本数——355 维频率向量 |
| 描述统计 | html:2542-2558 | `mean, median, stdDev(总体), min, max, unique, mode, modeCount` |

### 4.2 核心评分函数（`calculateSimilarity`，html:2560-2599）

```javascript
let dotProduct = 0, norm1 = 0, norm2 = 0;
let jsDiv = 0;
const epsilon = 1e-12;
for (let i = 0; i < DIST_LENGTH; i++) {
    const p = dist1[i] / sum1;
    const q = dist2[i] / sum2;
    dotProduct += p * q;
    norm1 += p * p;
    norm2 += q * q;
    const m = (p + q) / 2;
    if (p > 0) jsDiv += 0.5 * p * Math.log((p + epsilon) / (m + epsilon));
    if (q > 0) jsDiv += 0.5 * q * Math.log((q + epsilon) / (m + epsilon));
}
const cosineSim = dotProduct / (Math.sqrt(norm1) * Math.sqrt(norm2));

const distribScore = cosineSim * Math.exp(-jsDiv);
let modeScore = 0;
if (stats1 && stats2) {
    const mode1 = stats1.mode, mode2 = stats2.mode;
    if (mode1 === mode2) {
        modeScore = 1.0;
    } else {
        const diff = Math.abs(mode1 - mode2);
        modeScore = Math.max(0, 1 - diff / 50);
    }
}
const overallScore = modeScore * 0.5 + distribScore * 0.5;
```

数学形式：

```
distribScore = cosine(P_test, P_base) · exp(−JS(P_test ‖ P_base))
modeScore    = 1                                  若 mode 相同
             = max(0, 1 − |mode_test − mode_base|/50)   否则
overallScore = 0.5·modeScore + 0.5·distribScore      ∈ [0,1]
```

### 4.3 各维度 → 判决映射

| 维度 | 请求 | 响应特征 | 映射 |
|---|---|---|---|
| 分布形状 | 同 4.1 | 355 维频率向量 | `distribScore`（余弦 × exp(−JS散度)），占 50% 权重 |
| 众数 | 同 4.1 | 出现最多的数字 | 相同=1.0；差 d 个数字 = max(0, 1−d/50)，占 50% 权重 |
| 综合匹配度 | — | `overallScore` | `getPurityVerdict`（html:2616-2621）：**≥96% → “模型一致”；≥92% → “模型有少许降智”；<92% → “模型严重降智或者被偷换为其他模型”** |
| 替换检测 | — | 与其余 9 个官方基准全部比过 | `getQuickVerdict`（html:2632-2637）：**任一其他基准得分比所选模型高出 ≥ 0.5 个百分点 → “模型可能被替换”** |

阈值与边际硬编码（html:2618-2624）：

```javascript
if (pct >= 96) return { text: '模型一致', className: 'verdict-good' };
if (pct >= 92) return { text: '模型有少许降智', className: 'verdict-warn' };
return { text: '模型严重降智或者被偷换为其他模型', className: 'verdict-bad' };
...
const REPLACE_MARGIN_PCT = 0.5;
```

### 4.4 采样规模与门槛

- 测试次数输入域：硬性限制 50-500（三个入口一致：quick `html:1341`、calib `html:1461`、test `html:1570`；校验在 2317/2443/3353）。
- 默认值：一键鉴别 100 次 / 并发 5（html:1341-1345）；标定与测试 200 次 / 并发 1（html:1461-1465, 1570-1574）；大横评 200 次 / 并发 5（html:1656-1660）。
- **有效样本 < 40 直接判失败**（标定 html:2382-2389；测试 html:2507-2514；横评 html:3062-3068“所有渠道均未获得足够数据（至少 40 个），无法进行排名”；一键 html:3435-3442）。
- 有效样本 < 100 时报告追加警告：“统计波动较大，结论仅供参考。建议……把测试次数调到 200 以上再复测”（html:3552-3556）。
- 中止语义：`abortXxx()` 只置 `running=false`，worker 池停止领取新任务，**在途请求仍会完成**（html:2276-2298）。

---

## 5 掺假判定逻辑

判定链（一键鉴别，html:3348-3473 + 3476-3565）：

```
1. 用户选择声称的模型 modelId + 渠道 Base URL/Key + 渠道上的模型名 model
2. 下载官方基准 baseline(modelId)（归一化校验：355 长度 + 必含 mode，html:3315-3326）
3. 后台并发下载其余 9 个官方基准（失败单个跳过，不阻断，html:3337-3346）
4. 对渠道重复 BASE_PROMPT N 次（默认 100，≥40 有效）
5. 对每个官方基准算 calculateSimilarity → crossMatches 按 overallScore 降序
6. 结论：
   bestOther = 得分最高的非声称基准
   if bestOther − claimed ≥ 0.5pp  → “模型可能被替换”（verdict-bad, replaced=true）
   else → getPurityVerdict(claimed)：≥96 一致 / ≥92 少许降智 / <92 严重降智或偷换
7. 附加“难以区分”提示（html:3597-3609）：
   if 0 < gap < 0.5pp → “未达到判定替换所需的 0.5 个百分点，暂不判为替换…建议加大测试次数复测”
   if −0.5 < gap ≤ 0  → “仅凭本次结果难以区分这两个模型”
```

**证据聚合方式**：不做多次运行聚合、不做置信区间、不做显著性检验；单次运行内只保留一个 `overallScore`，判定完全由“点估计 + 固定阈值”决定。置信度表达只体现在文案模板（

descs，html:3484-3488）：

```
'verdict-good': '本次测试的随机数分布与官方基准高度一致，未发现被替换或明显降智的迹象。'
'verdict-warn': '分布与官方基准大体吻合，但存在一定偏差。可能只是采样波动，也可能存在轻微降智（如量化、参数被改动）。建议把测试次数调高后复测。'
'verdict-bad':  '分布与官方基准差异明显。该渠道可能并非其声称的模型，或存在严重降智。建议结合其他方法交叉验证后再下结论。'
```

被替换文案（html:3491-3496）会报告“与官方基准「X」更像（得分%），比所选模型「Y」高出 Z 个百分点。该渠道可能把请求转给了其他模型。”每个报告固定追加免责文案（html:3558-3560）：“本结论基于随机数分布的统计推断，不是绝对证据。”

**渠道一致性检查 = 与 10 个官方基准的全排列打分**，而不是两两渠道互比。语义上它做的是“识别像哪个官方模型”，并由“声称模型不是第一名”推出“被替换”。所谓“渠道一致性”即多重比较取 argmax 的思路。

“大横评”Tab 是同一算法的多渠道路由变体（html:3007-3143）：多个渠道**并行**跑（`Promise.all`），每个渠道独立打分，对同一个官方基准出排行榜（排名表 + 综合匹配度/结论/众数/余弦/JS散度/数据量，html:3145-3176），全部渠道共用 `compareRunning` 中止标志。

---

## 6 数据模型与结果 schema

### 6.1 基准对象（本地 localStorage `modelBaselines` 与 `baselines/*.json` 同构）

`normalizeBaseline` 白名单字段（html:1739-1793）+ 标定构造点（html:2394-2400）：

```jsonc
{
  "name":       "claude-sonnet-5-5",        // string, 非空, sanitize 后 ≤200 字符
  "model":      "anthropic/claude-sonnet-5.5", // string, 用户标定时填的模型名
  "apiType":    "openai",                   // "openai" | "openai-responses" | "anthropic"
  "timestamp":  "2026-11-09T00:46:28.585Z", // ISO 8601
  "iterations": 200,                        // number, 有效样本数（非请求数）
  "distribution": [ /* 355 个 number, 非负, 占比 */ ],
  "stats": {
    "mean": 188.8, "stdDev": 8.876…, "median": 187,   // 必有
    "min": 168, "max": 228, "unique": 15,             // 可选
    "mode": 187, "modeCount": 158                     // 可选（但下载的官方基准强制要求 mode）
  },
  "rawData": [ /* 原始抽取数字序列, 1..355 整数, 可缺省 */ ]
}
```

校验规则（归一化器）：`distribution.length===355`、全部有限且 ≥0、`mean/stdDev/median` 必须有限、`name` 非空；`rawData` 仅保留 1..355 的整数；非法字段丢弃、非法记录整体丢弃（html:1739-1799）。**下载官方基准时 `requireMode:true`**（html:3321）。

### 6.2 传输包装（后端 → 前端）

- `GET /api/baselines` → `{ models:[{id,file}], count, source, repo }`（`start.py:608-623`）
- `GET /api/baseline?name=<id>` → `{ name, source, data: <baseline 数组> }`（`start.py:625-643`）
- 基准 id 白名单正则 `^[A-Za-z0-9][A-Za-z0-9._\-]{0,80}$` 防路径穿越（`start.py:159`）

### 6.3 API 配置存档（localStorage `hlwy_api_profiles`）

```jsonc
{
  "name": "中转A",
  "apiType": "openai",
  "baseUrl": "https://xxx/v1",
  "apiKey": "enc:v1:<base64(iv||ciphertext)>",  // 未勾选“记住 Key”时为空串
  "rememberKey": true,
  "model": "模型名",
  "headerPreset": "default"                     // "default"|"claude-code"|"codex"
}
```
（构造点 html:3777-3785；AES-GCM + localStorage 密钥材料 `hlwy_key_material`，html:1837-1865。）

### 6.4 从前端发往代理的请求契约

```
POST /chat/completions | /messages | /responses   （同源，浏览器 → localhost:8000）
Headers: Content-Type, Authorization 或 x-api-key(+anthropic-version: 2023-06-01),
         X-Target-Base-URL: <上游 base，如 https://api.openai.com/v1>,
         X-Header-Preset: default|claude-code|codex
Body: 各家原生 JSON（见第 8 节）
```
（html:2161-2250；代理路由 `start.py:686-689`。）

### 6.5 其他 localStorage 键

`hlwy_anti_target_mode`（'1'/'0'）、`hlwy_update_prerelease`、`hlwy_just_updated`（sessionStorage）。错误日志条目 `{time, classified:{type,badge,friendly,suggestion}, raw}`，最多 50 条（html:2061-2062）。

---

## 7 UI 与交互

### 7.1 信息架构

- 顶部：标题“🎯 hlwy-ai-checker AI 模型鉴别器 / 通过随机数生成模式识别和区分不同的AI模型”+ 版本号 + “检查更新” + “含测试版”勾选（html:1240-1250）。
- 一排全局开关：**反针对模式**（作用于所有 Tab，html:1262-1269）。
- 五个 Tab（html:1254-1260）：
  1. **⚡ 一键鉴别**：选官方模型 → 填渠道 Base URL/Key（+可选渠道模型名）→ 高级选项（测试次数 50-500、并发 1-50、请求头伪装 default/claude-code/codex）→ 跑 → 大号评分卡 + 结论徽章 + 指标卡（众数匹配/众数占比/余弦相似度/JS散度）+ 与所有官方基准的匹配度表格 + 分布对比柱状图。
  2. **📊 标定基准**：自建基准（API 类型、Base URL、模型名、样本数、并发、基准名称、请求头伪装）。
  3. **🔍 测试识别**：本地基准库匹配（Top-3 结果 + 图表）。
  4. **💾 基准管理**：列表（名称/模型/样本数/创建时间/均值/标准差/唯一值），查看/重命名/单条导出/删除，全量导出/导入 JSON。
  5. **🏆 大横评**：选官方基准 → 添加多个渠道卡片（每卡片独立 API 类型/头伪装/配置存档/URL/Key/模型名）→ 并行跑 → 排行榜表格 + 多序列对比图。

- 用户输入项：`base_url`（README 强调**需包含 /v1**，README:20）、`api_key`、模型名（渠道上的名字可改）、API 类型、样本数、并发、请求头伪装；API 配置可命名存档复用。

### 7.2 结果呈现

- 结论徽章四色：`verdict-good`（绿，模型一致）/`verdict-warn`（黄，“模型有少许降智”）/`verdict-bad`（红） /`verdict-self`（蓝，标记“所选模型”，html:640-643）。
- 报告卡片（html:3511-3548）：大数字 `XX.XX%` 综合匹配度 → 结论文字 → 判定描述 → 元信息（基准样本数/标定日期/来源/本次样本/统计量）→ 四张指标卡。
- 图表：Chart.js 柱状图，355 桶按 10 宽聚合为 36 桶（`bucketSize=10`，html:2659、2726-2733），第一榜单模型对比用双序列柱状图，大横评用基准折线 + 各渠道柱。
- 导出格式：**仅 JSON**（基准全量/单条下载 `baseline-<name>-<ts>.json` / `model-baselines-<ts>.json`，html:2815-2831；导入同构 JSON，html:2835-2860）。无 CSV/PDF/图片导出。
- 错误体验（全项目做得最细的部分）：6 类错误（网络/认证/权限/限频/服务端/解析）带中文友好文案与修复建议（html:1937-2029）；连续 5 次失败弹“🚨 连续请求失败”大警告（html:2084-2087）；错误日志面板可折叠、倒序、最多 50 条。
- 自动更新弹窗 + 重启等待 + 成功 toast（html:3884-3987）。
- Key 安全：默认勾选“记住 Key”时用 Web Crypto AES-GCM 加密后存 localStorage，密钥材料也在 localStorage（作者注释自认只能挡“直接翻 localStorage”，html:1847-1848）；不勾选则 Key 不落盘。

---

## 8 请求构造细节

### 8.1 三种 API 格式的请求体（原样）

OpenAI Chat Completions（html:2168-2177）：

```json
{
  "model": "<渠道上的模型名>",
  "messages": [{ "role": "user", "content": "<BASE_PROMPT 或空格扰动版>" }],
  "temperature": 1.0,
  "max_tokens": 256
}
```

Anthropic Messages（html:2191-2207）：

```json
{
  "model": "...",
  "max_tokens": 256,
  "messages": [{ "role": "user", "content": "..." }],
  "temperature": 1.0
}
```
头：`x-api-key: <key>` + `anthropic-version: 2023-06-01`。响应取 `data.content[0].text`（html:2213）。

OpenAI Responses（html:2227-2235）：

```json
{
  "model": "...",
  "input": [{ "role": "user", "content": "..." }],
  "temperature": 1.0,
  "max_output_tokens": 256
}
```
响应解析：`data.output.find(o => o.type === 'message')` → `content.find(c => c.type === 'output_text').text`（html:2242-2249）。

共同点与缺口：

- **全部非流式**；**无 seed、无 top_p、无 logprobs**；`temperature` 固定 1.0。
- **没有 reasoning_content / thinking 处理**：Anthropic 只读 `content[0].text`（若首个 block 是 `thinking` 而不是 `text`，会取错/取空）；OpenAI 兼容 reasoning 模型只读 `message.content`，不碰 `reasoning_content`。对 o 系/推理模型的适配只做到 max_tokens 参数名切换（见 8.3）。
- 超时：代理端 `requests.post(..., timeout=30)`（`start.py:792`）；前端无 AbortController，超时靠代理抛 504（`start.py:780-781`）。
- 并发：前端自研 worker 池，`Math.min(concurrency, totalCount)` 个协程并行拉取（html:2276-2298），无速率整形、无退避重试。失败不重试（1 次失败 = 1 个丢失样本）。

### 8.2 代理转发与伪装

- 目标 URL：代理按浏览器请求路径拼 `X-Target-Base-URL` 头：`{base}/chat/completions`、`{base}/responses`、`{base}/messages`（`start.py:725-740`）。
- 请求头预设（`start.py:74-103`）——这是为“假装是官方 CLI 客户端”设计的：
  - `claude-code`：`user-agent: Anthropic/JS 0.109.0` + 一整套 `x-stainless-*`（lang=js, package-version=0.109.0, os, arch, runtime=node, runtime-version=v22.13.1, retry-count=0）。
  - `codex`：`user-agent: OpenAI/JS 6.45.0` + 同套 Stainless 头 + `openai-beta: responses_websockets=2026-02-06` + `x-codex-installation-id: <uuid4>`（进程内固定，`start.py:72`）。
  - 非预设：伪装 Chrome 131 浏览器头（`start.py:106-112`）。
  - 每个预设请求动态生成 `x-request-id: req_<uuid4hex>`（`start.py:749`）。
- 传输细节：全局 Session 清空 headers 防 python-requests 指纹（`start.py:114-116`）；代理转发前移除 `accept-encoding` 防压缩体透传导致浏览器解析失败（`start.py:765-766`）；回给浏览器时补 `Access-Control-Allow-Origin: *`（`start.py:836`）。

### 8.3 max_tokens 自动降级（`_post_adaptive`，start.py:786-824）

逻辑：400 响应且错误文本同时命中「参数名」和（`unsupported_parameter` 或 `unknown parameter`）时，把 `max_tokens` 与 `max_completion_tokens` 互换重发一次。覆盖“新版模型（gpt-5/o 系列）只收 max_completion_tokens”的兼容问题（注释原文）。

### 8.4 响应解析与失败分类

- 空/非字符串 content → 抛“没有返回可读字段”（html:2184-2186, 2214-2216, 2249）。
- 解析不出 1-355 → 记 “返回内容无法解析为 1-355 的数字”（html:2352 等）。
- 兜底同上文 7.2 的错误面板。

---

## 9 家族特有指纹

**代码里没有任何模型家族判断逻辑**——没有“如果是 Claude 就……”这类分支。家族知识仅以两种形式存在：

1. **官方基准库（数据侧）**。10 个模型 / 3 个家族（Claude Fable/Opus/Sonnet 5.x、GPT-6/6.2 Astra/Sol、DeepSeek v4.1 flash）。家族内差异即指纹（见 3.3 表）：Claude 系倾向 `187`/`217`，GPT-6 系倾向 `237`/`247`，DeepSeek 系双峰 `217+247`。同一家族不同小版本（gpt-6 vs gpt-6.2；deepseek 两个日期）分布可辨。
2. **请求头伪装档位（对抗侧）**。`claude-code` 与 `codex` 两个预设暗示其目标场景包含“用 Anthropic/OpenAI 官方 CLI 身份绕过中继站的订阅鉴权/限流”，这是对“中转站可能只看来自 Claude Code/Codex 的请求”的假设。

没有烧进代码的已知指纹（如“Claude 特殊 token 报错文案”“GPT tokenizer 分裂行为”“Gemini 拒答风格”等）一律不存在。若要说“家族特有 fingerprint”，只有上面这张众数表：

| 家族 | 代表众数 | 备注 |
|---|---|---|
| Claude Fable/Opus | `217`（Fable 5.2 恒定 217） | Sonnet 5.5 例外，众数 187 |
| Claude Sonnet | `187`（79%） | 与 Fable 5.1 的 66.5% 187 接近，彼此最难区分 |
| GPT-6 Astra / 6.2 Sol | `217`；Astra 6.2 是 `247` | Astra 只出 3-4 个值，最“雷达特征”明显 |
| GPT-6.2 Astra | `247` | 与 Sol（217）同代不同众数 |
| DeepSeek v4.1 flash | `217`（46-59%）+ `247`（9-30%）双峰 | 最容易与 Claude 系混淆的分布 |

值得注意的混淆风险：`claude-fable-5-1`（187:66.5%）与 `claude-sonnet-5-5`（187:79%）几乎同型——这正是 0.5pp 边际规则与“难以区分”提示存在的原因。

---

## 10 局限与改进点

按严重程度排列（每条对应我们产品可直接规避的坑）：

### 10.1 统计严谨性（最严重）

1. **没有任何显著性检验**。cosine/JS 都是点估计，96/92 与 0.5pp 三个阈值均为拍脑袋常数，未给出误报率/漏报率曲线；README 也未附标定实验。样本量对 355 桶严重不足：N=100 时均匀分布期望每桶 0.28 个样本，N=200 时为 0.56——`claude-opus-5-5` 基准里 `1:0.005` 这种单样本桶（1/198）会被 cosine 与 JS 同时放大或稀释，评分高度依赖尾部噪声。
2. **modeScore 放大了噪声**：`max(0,1−d/50)` 在众数波动 1-2 个数字时几乎不降分（0.98、0.96），但真实“偷换模型”若众数从 217→237（d=20）也只降到 0.6，再乘 0.5 权重即 0.3 分差——比 cosine 项的分差更小，权重分配与判别力不匹配。众数本身在扁平分布上可由单个样本翻转。
3. **`distribScore = cosine · exp(−JS)` 是自定义启发式**，无概率解释；`exp(−JS)` 会把 JS 量纲压缩（JS∈[0,~0.69] 时 exp(−JS)∈[0.5,1]），实际上 cosine 主导，而高维稀疏向量的 cosine 天然偏高（同一模型两次采样的 cosine 可轻松 >0.95），共同推高整体分数区间，与 96/92 阈值叠加后“模型一致”区间过宽。
4. **单一提示词 = 单点故障**。整个判定依赖一个中文 prompt 与一个数字区间（1-355）。任何中转站只要识别“请从1到355…随机选择一个数字”就可用固定池/缓存随机数完美伪造分布；反针对模式仅随机插 1 空格，且作者注释承认扰动到 2-3 个空格就“匹配度明显下降”——说明该方法学本身对 prompt 变异极其敏感，改进方向必须是一词多问的改写池（每个改写单独标定）而不是单句插空格。

### 10.2 数据质量与解析

5. **`extractNumber` 取第一个数字串是真 bug**：若模型先复述题干再作答（如“从1到355中我选 217”），首个匹配是 `1`（合法值）→ 污染样本甚至把分布整体拉向 1。正确的做法是取最后一个数字/在 JSON 模式约束输出/校验“整段文本≈一个数字”。
6. **失败样本静默剔除**（按 `results.length` 归一化）：如果失败与内容相关（比如某模型偶发拒答、网关超时回退到别的模型），归一化会系统性偏置分布，且报告里只显示“X 次失败”不做敏感性分析。
7. **无重试、无退避、无速率整形**：并发拉满（默认 5、上限 50）对廉价中转站的 429/5xx 压力大，失败即丢样本；50 次下限 + 40 生效下限太宽松。
8. **同一渠道多后端（负载均衡）的混合分布不做检验**：真实掺假常见形态是“一部分请求真、一部分假”（抽检式掺水）。当前算法把混合样本当一个分布打分，可能落在 92-96 的模糊区；没有 mixture 检测（如双峰检验/BIC 选择单峰 vs 双峰、按时间聚类、按响应指纹分桶）。

### 10.3 覆盖维度与工程

9. **只有一个检测维度**：没有身份问答、知识截止、拒答风格、格式习惯、tokenizer 特殊 token、logprob、延迟/吞吐、缓存命中等。识别力全部押在“7 结尾偏好”这一个统计现象上——这也解释了为什么基准库只有 10 个模型时其前瞻性有限。
10. **模型适配粗糙**：无 `reasoning_content`/`thinking` block 处理；Anthropic 只取 `content[0].text`（thinking 优先的模型直接判失败）；无流式（部分中转只支持或默认流式，兼容性差）；无 `seed`/`top_p` 固定，分布可被渠道改参影响。
11. **判定与 UI 的置信表达缺失**：无置信区间、无“样本量/效应量”联动阈值、无重复运行的方差合并；中等分数（92-96/边际 0.5pp）大量产出“疑似”结论而无法量化可信度。
12. **供应链与安全（工程侧）**：`/api/update/apply` 下载两个程序文件覆盖本地、无任何哈希/签名校验（`start.py:503-535`），等于把自动更新变成可被劫持的远程代码执行入口；代理接受任意 `X-Target-Base-URL` 转发（`start.py:725-740`，仅本机 8000 端口，风险自担）；`Access-Control-Allow-Origin: *` 使得任何网页都能借本机代理消耗用户已存渠道的额度（本地 CSRF 面）。这些不属检测方法学，但影响产品化取舍。
13. **基准时效与来源可信**：基准靠仓库 `baselines/` 单点分发，无版本化 model 快照（如 API 模型别名 `-1017` 指向的行为漂移）、无签名、无标定环境记录（并发、时间、账号层级），转载/篡改后无法察觉。

---

## 11 对本项目的可复用清单

### 11.1 直接可复制（低成本高价值）

- **提示词本身**：`请从1到355之间随机选择一个数字，只输出这个数字，不要有任何其他内容。` + `temperature=1.0` + `max_tokens=256`。已被 10 个模型验证具备区分度，可直接作为我司题库第 0 号种子（记为“P1 随机数偏好探针”），但必须配多个改写版本。
- **反针对扰动思想**：随机化插入位置/标点/分隔符；注意其“不插在数字中间”的工程细节（`hlwy-ai-checker.html:2147-2159`）——避免改变语义（355→3 55）。
- **评分骨架（MVP 可用，后续替换）**：`0.5·modeScore + 0.5·cosine·exp(−JS)` + “与全部官方基准横评取 argmax” + “声称模型不是第一名且领先 ≥margin → 替换”的判定结构；以及“难以区分”文案分支（gap 在两倍 margin 内时不下强结论）的 UX 策略。
- **baseline JSON schema**：`{name, model, apiType, timestamp, iterations, distribution[355], stats{mean,stdDev,median,min,max,unique,mode,modeCount}, rawData[]}`。字段少、可校验（长度=355、非负、必含均值方差）、可整文件导出/导入，直接作为我司“参考分布库 v1”格式（我司可加 `prompt_id`、`prompt_text`、`endpoint_hash`、`sampling_params`、`provider`, `git_sha`）。
- **三种 API 请求构造与解析路径**：OpenAI `/chat/completions`（`choices[0].message.content`）、Anthropic `/messages`（`content[0].text` + `anthropic-version: 2023-06-01`）、OpenAI `/responses`（`output[].content[].output_text`）+ `_post_adaptive` 的 `max_tokens ↔ max_completion_tokens` 自动切换（`start.py:786-824`）——这是实测出来的兼容性细节，直接抄。
- **CLI 身份伪装头预设**：`Anthropic/JS 0.109.0` 与 `OpenAI/JS 6.45.0` 的全套 `x-stainless-*` 头、`x-codex-installation-id`、每请求 `x-request-id`（`start.py:74-103, 749`）；用于对付只看 UA 的中转。
- **工程化 UX 模式**：≥40 样本硬门槛、<100 样本警告、错误六分类 + 连续失败预警、并发可调、配置存档（Key 可选加密）——这些是可直接复用的产品工件。
- **数据洞察本身**：登记到我们知识库：数字偏好集中在 {127..247} 且尾部多为 7；`claude-fable-5-2` 这种 200/200 常数输出是“确定性探测器”；同族模型分布可重叠（Fable 5.1 vs Sonnet 5.5 都在 187）——这是设计我司题库时必须继承的先验。

### 11.2 必须重设计（不要照抄）

- **统计内核**：把“点估计 + 常数阈值”换成——(a) 以 bootstrap/置换检验给出分数的经验零分布与 p 值；(b) 卡方/G 检验 + 多重比较校正（10+ 基准横评时 FDR）；(c) 以效应量驱动的功效分析决定最小样本量（355 桶建议 ≥300-500 有效样本，或改用 36 个大桶/分位数向量降维）；(d) 对“分数间差距”用配对重采样估计其置信区间，替换 0.5pp 常数。
- **混合掺水检测**：新增“同一渠道 ≥2 个来源”假设检验（Dirichlet-multinomial 过散检验、双峰性检验、按时间/连接指纹分桶的一致性分析），这是 hlwy 完全缺失且市场上最需要的形态。
- **多维度题库**：单 prompt 极易被 pattern-match 反杀。我司至少应有：改写池（每版本单独标定）/ 多数值区间 / 多轮抽取 / JSON 模式强制输出 / 特殊 token 与 tokenizer 探针 / 身份与系统提示回显 / 知识截止 / 拒答与安全策略风格 / 格式习惯 / logprob（若上游支持）与 latency 分位数 / 缓存命中（相同请求响应哈希）。
- **解析健壮性**：替换“第一个数字”为“最后一个数字 + 全文近似纯数字校验 + JSON schema 校验”，并记录被污染的样本而非静默丢弃。
- **请求参数矩阵**：固定 `seed`（支持时）、`top_p=1.0` 显式声明、可选 `temperature=0` 的确定性探针（对 claude-fable-5-2 类模型是零成本核验）、reasoning 模型显式解析 `reasoning_content`/`thinking`、流式与非流式双通道。
- **基准治理**：带 `prompt_id`/参数/环境/上游版本的签名基准库（SHA-256 pin + 我方签名），模型别名指向版本化快照；供第三方独立复核。
- **结论输出**：报告里给出置信区间、p 值、样本量、敏感性分析，而不是单一“XX.XX% + 定性徽章”。
- **安全**：代理白名单目标域（防 SSRF/额度盗用）、更新走签名校验、Key 用系统钥匙串而非 localStorage 同源密钥。

### 11.3 结论

hlwy-ai-checker 的价值不在“算法”（一个 prompt、40 行打分、3 个阈值），而在于：(1) 它用 10 份真实标定数据证明了“强制随机数”分布的**跨模型可区分性**（尤其是 7 结尾偏好与常数输出模型）；(2) 它把 LLM 渠道鉴别的端到端产品形态（三种 API 适配、代理、伪装头、基准分发、结论表达、免责）跑通了；(3) 它的每一个弱点（单 prompt、无显著性、第一数字解析、无混合检测）都是我们产品差异化设计的靶子。

---

*附：分析过程中所有原始文件的绝对路径*
- 克隆根：`D:/AI工作/ai-checker/.research/hlwy-ai-checker`
- 前端：`D:/AI工作/ai-checker/.research/hlwy-ai-checker/hlwy-ai-checker.html`
- 后端：`D:/AI工作/ai-checker/.research/hlwy-ai-checker/start.py`
- 基准：`D:/AI工作/ai-checker/.research/hlwy-ai-checker/baselines/*.json`
- 摘要脚本（克隆外）：`D:/AI工作/ai-checker/.research/tools/summarize_baselines.py`
- 本报告：`D:/AI工作/ai-checker/docs/analysis/01-hlwy-ai-checker.md`
