"""SPA 路由一致性测试（无浏览器依赖）。

背景：``aichecker/web/static/app.js`` 的 ``route()`` 按 ``routes[name]`` 分发视图，
但运行详情注册名是 ``routes.runsDetail``，导致 ``#/runs/<id>`` 一直渲染运行列表。
本文件用正则/字符串断言把这类“注册名 vs 分发名不一致”挡在测试里，并断言
``#/runs/<id>`` 的分支存在。

覆盖：
* ``routes.*`` 注册键集合 == 可达视图集合（导航 data-view ∪ 参数化路由映射值 ∪
  app.js/index.html 里出现的 ``#/<name>`` 链接）；
* ``route()`` 通过 ``PARAM_ROUTES``/``resolveView`` 分发，``runs`` → ``runsDetail``；
* index.html 导航 data-view 都能命中已注册视图；
* 运行列表有「详情」入口、详情页有返回列表入口、详情页展示套件/耗时/进度；
* 探测台账只渲染 endpoint/http_status/延迟/token，不出现 payload/api_key；
* 套件展示层过滤 ``panel_sync`` 哨兵（按 /api/checks 注册检测项过滤）。

若本机有 node，还会：
* 跑 ``node --check`` 校验 app.js 语法；
* 抽取 app.js 的 router / 套件过滤片段在 node 里执行，真实断言 ``#/runs/3``
  分发到 ``runsDetail``、``#/targets?instance_id=1&enabled=false`` 的查询串原样
  传入视图、``panel_sync`` 被过滤。无 node 时这些用例 skip（其余静态断言照跑）。
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
APP_JS = ROOT / "aichecker" / "web" / "static" / "app.js"
INDEX_HTML = ROOT / "aichecker" / "web" / "static" / "index.html"

# 每个视图只渲染一段的最小期望集合，防止“注册了但永远分发不到”。
EXPECTED_VIEWS = {"dashboard", "discovery", "targets", "runs", "runsDetail", "banks", "settings"}
# 导航里出现的视图（runsDetail 是从 runs 列表点进去的参数化视图，不在导航上）。
EXPECTED_NAV_VIEWS = {"dashboard", "discovery", "targets", "runs", "banks", "settings"}

NODE = shutil.which("node")


def _read(path: pathlib.Path) -> str:
    assert path.is_file(), f"缺少文件：{path}"
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def src() -> str:
    return _read(APP_JS)


@pytest.fixture(scope="module")
def html() -> str:
    return _read(INDEX_HTML)


def registered_views(src: str) -> set[str]:
    return set(re.findall(r"^routes\.([A-Za-z0-9_]+)\s*=", src, re.M))


def param_routes(src: str) -> dict[str, str]:
    m = re.search(r"const PARAM_ROUTES = \{(?P<body>[^}]*)\}", src)
    assert m, "app.js 里找不到 PARAM_ROUTES 表"
    return dict(re.findall(r"([A-Za-z0-9_]+)\s*:\s*'([A-Za-z0-9_]+)'", m.group("body")))


def route_body(src: str) -> str:
    m = re.search(r"^function route\(\) \{(?P<body>.*?)^\}", src, re.M | re.S)
    assert m, "app.js 里找不到 route() 函数"
    return m.group("body")


def nav_views(html: str) -> set[str]:
    return set(re.findall(r'data-view="([^"]+)"', html))


def hash_names(text: str) -> set[str]:
    """文本里出现的 ``#/<name>`` 视图名（含 ``#/runs/${id}`` 这种片段）。"""
    return set(re.findall(r"#/([a-z][a-z0-9_]*)", text))


def func_body(src: str, header_regex: str) -> str:
    m = re.search(header_regex + r"\s*\{(?P<body>.*?)^\}", src, re.M | re.S)
    assert m, f"找不到函数体：{header_regex}"
    return m.group("body")


def region(src: str, start: str, end: str) -> str:
    """取 [start, end) 之间的源码片段（start/end 为普通字符串或正则，正则需已锚定）。"""
    i = src.find(start) if isinstance(start, str) else None
    if i < 0:
        m = re.search(start, src, re.M | re.S)
        assert m, f"找不到起始标记：{start}"
        i = m.start()
    m = re.search(end, src[i:], re.M | re.S)
    assert m, f"找不到结束标记：{end}"
    return src[i:i + m.start()]


# --------------------------------------------------------------------- 注册表


def test_registered_views_are_exactly_the_reachable_ones(src, html):
    reg = registered_views(src)
    assert reg == EXPECTED_VIEWS, f"routes 注册键与预期不符：{sorted(reg)}"

    reachable = nav_views(html) | set(param_routes(src).values()) | hash_names(src + html)
    orphans = reg - reachable
    assert not orphans, (
        f"这些视图注册了但没有任何 hash/导航能到达（典型症状：#/runs/<id> 修好前的 runsDetail）：{sorted(orphans)}"
    )
    missing = reachable - reg
    # app.js 里的 #/<name> 片段（如 #/runs/${id}）必须都有对应注册或参数化映射。
    assert not missing, f"有 hash 指向未注册的视图：{sorted(missing)}"


def test_nav_data_view_views_are_registered(src, html):
    nav = nav_views(html)
    assert nav == EXPECTED_NAV_VIEWS
    assert nav <= registered_views(src)


def test_route_dispatches_via_param_routes(src):
    body = route_body(src)
    assert (re.search(r"routes\[resolveView\(", body)
            or ("const view = resolveView(" in body and "routes[view]" in body)), \
        "route() 必须用 resolveView() 解析视图名"
    assert "routes.dashboard" in body, "route() 必须保留 dashboard 兜底"
    resolve = func_body(src, r"function resolveView\(name, arg\)")
    assert "PARAM_ROUTES" in resolve, "resolveView() 必须通过 PARAM_ROUTES 解析参数化路由"

    params = param_routes(src)
    assert params.get("runs") == "runsDetail", "runs/<id> 必须分发到注册的 runsDetail"
    assert "runsDetail" in registered_views(src)
    assert "runs" in registered_views(src), "#/runs（无参数）仍要渲染列表"


def test_parameterized_links_have_a_param_route_mapping(src, html):
    """#/<name>/${...} 形式的链接（点进去带 id）必须有 PARAM_ROUTES 映射。"""
    linked = set(re.findall(r"#/([a-z][a-z0-9_]*)/\$\{", src + html))
    assert linked, "预期至少存在一个形如 #/runs/${id} 的链接"
    params = param_routes(src)
    assert linked <= set(params), f"这些参数化链接没有路由映射：{sorted(linked - set(params))}"


# ------------------------------------------------------------- 详情页 / 列表


def test_runs_list_has_detail_entry(src):
    body = region(src, "const runsTable = (runs, catalog, context = {})", r"\nconst findingsTable")
    assert "detailHref(r.id" in body, "运行列表每行要有进入详情的链接"
    assert "查看详情" in body, "运行列表的入口文案应为「详情」"
    assert "targetHistoryHref(r.target_id, context.query)" in body
    assert "#${esc(r.target_id)}" in body, "删除目标后仍需按稳定 target_id 打开历史"


@pytest.mark.skipif(NODE is None, reason="本机没有 node，跳过 JS 行为校验")
def test_run_row_without_target_name_does_not_claim_deletion(src, tmp_path):
    table = region(src, "const runsTable = (runs, catalog, context = {})", r"\nconst findingsTable")
    escape = src[src.index("const esc ="):src.index("const fmtTs =")]
    links = src[src.index("function runTargetId("):src.index("const runsTable =")]
    script = escape + links + table + r"""
const assert = require('node:assert/strict');
const maskSecrets = value => value;
const safeJson = JSON.parse;
const conclusionText = () => 'pass';
const statusPill = () => '';
const suiteLabel = () => '';
const compactRunMetrics = () => '';
const fmtTs = () => '';
const html = runsTable([{ id: 7, target_id: 42, status: 'completed' }], null, { query: new URLSearchParams() });
assert.match(html, /target_id=42/);
assert.match(html, /#42<\/a> 目标/);
assert.doesNotMatch(html, /已删除|不可用/);
console.log('unnamed target row remains neutral');
"""
    path = tmp_path / "run_row_target_label.cjs"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr


def test_runs_detail_view_and_load_run(src):
    detail = func_body(src, r"routes\.runsDetail = async \(id, query, routeToken = activeRouteToken\) =>")
    assert "detailBackHref(query)" in detail and "返回运行记录" in src, "详情页要有返回列表的入口"

    load = func_body(src, r"async function loadRun\(id, routeToken = activeRouteToken\)")
    # 基本信息：id / 目标 / 状态 / 进度 / 请求 / tokens / 耗时 / 套件
    for field in ("run.id", "requests_used", "tokens_used", "fmtDuration", "suiteLabel((run.suite"):
        assert field in load, f"详情页基本信息缺少 {field}"
    assert "!cancelledCheckIds(s).has(checkId)" in load
    assert "data-record-retry" in load and "本页请求记录加载失败" in load
    assert "各项检测结论" in load and "发现" in load, "详情页要有结果与 findings 区块"
    assert "include_records=false" in load and "/findings" in load and "/probes" in load
    assert "run_results" in load and "run_findings" in load and "run_probes" in load
    # 探测台账可折叠
    assert "<details" in load and "请求明细" in load, "探测台账要可折叠"
    # 进度条与轮询兼容：run.progress 或 data.progress.percent
    assert "data.progress" in load


def test_check_card_renders_display_values_and_conclusions_without_raw_metrics(src):
    body = func_body(src, r"function checkCard\(r\)")
    for field in ("statusPill(conclusion)", "display?.title", "display?.detail", "reportRowsHtml(display, r.check_id)"):
        assert field in body, f"检测项卡片缺少 {field}"
    assert "summary" in body
    assert "r.metrics" not in body, "结果卡片不得将原始 metrics JSON 渲染到页面"
    assert "查看证据字段" not in body
    assert "r.score" not in body
    assert "risk_grade" not in body


# ------------------------------------------------------------------ 隐私边界


def test_probes_table_renders_only_safe_fields(src):
    body = func_body(src, r"function probesTable\(probes\)")
    low = body.lower()
    for forbidden in ("payload", "api_key", "authorization", "authorization:"):
        assert forbidden not in low, f"探测台账不得渲染 {forbidden}（可能含凭据）"
    for field in ("p.endpoint", "p.http_status", "p.latency_ms", "p.ttft_ms",
                  "p.reported_prompt", "p.reported_completion", "p.reported_cached",
                  "p.reported_cache_read", "p.local_prompt_tokens", "p.local_completion_tokens"):
        assert field in body, f"探测台账缺少必要字段 {field}"


# ------------------------------------------------------------- panel_sync 哨兵


def test_suite_display_filters_panel_sync_sentinel(src):
    m = re.search(r"const SUITE_SENTINELS = new Set\(\[(?P<body>[^\]]*)\]\)", src)
    assert m, "找不到 SUITE_SENTINELS 定义"
    assert "'panel_sync'" in m.group("body"), "SUITE_SENTINELS 必须包含 panel_sync 哨兵"
    items = func_body(src, r"function suiteItems\(suite, catalog\)")
    assert "SUITE_SENTINELS.has(id)" in items, "suiteItems 必须先剔除哨兵"
    assert "catalog.ids.has(id)" in items, "有 /api/checks 目录时应只保留已注册检测项"
    assert "/api/checks" in src, "套件过滤要基于 /api/checks 的已注册检测项 id"
    # findings / results 自带 check_id，不应依赖 suite 列表渲染
    assert "suite" not in func_body(src, r"function checkCard\(r\)")
    assert "suite" not in region(src, "const findingsTable =", r"\nconst safeJson")


# --------------------------------------------------------- 既有功能不回退


def test_hash_query_filters_kept(src):
    """#/targets?instance_id=1&enabled=false 的筛选解析与同步不能被路由改动破坏。"""
    read = func_body(src, r"function readTargetFilters\(\)")
    assert "location.hash" in read and "URLSearchParams" in read
    apply = func_body(src, r"function applyTargetFilters\(filters\)")
    assert "history.replaceState" in apply and "'#/targets'" in apply
    for field in ("instance_id", "account_type", "account", "enabled", "source", "q"):
        assert f"'{field}'" in src, f"筛选字段 {field} 丢失"
    assert "bulk_toggle" in src and "批量启用" in src and "批量停用" in src
    assert "newTargetModal" in src and "编辑目标" in src, "新建/编辑目标弹窗必须保留"


# ------------------------------------------------------------ node 侧的真实执行


@pytest.mark.skipif(NODE is None, reason="本机没有 node，跳过 JS 语法/行为校验（静态断言仍已覆盖）")
def test_node_syntax_check():
    proc = subprocess.run([NODE, "--check", str(APP_JS)], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, f"node --check 失败：{proc.stderr}"


HARNESS_TEMPLATE = r"""
// 由 tests/test_spa_routes.py 从 app.js 抽取片段拼装，仅验证路由分发与套件过滤。
const calls = [];
globalThis.window = { addEventListener: () => {} };
globalThis.document = { querySelectorAll: () => [], querySelector: () => null };
globalThis.$$ = () => [];
globalThis.location = { hash: '' };
globalThis.stopArtifactPreviews = () => {};

{router}

{suite}

const qs = (query) => (query && query.toString() ? query.toString() : null);
routes.dashboard = (arg, query) => calls.push(['dashboard', null, qs(query)]);
routes.discovery = (arg, query) => calls.push(['discovery', null, qs(query)]);
routes.targets = (arg, query) => calls.push(['targets', arg ?? null, qs(query)]);
routes.runs = (arg, query) => calls.push(['runs', arg ?? null, qs(query)]);
routes.runsDetail = (arg, query) => calls.push(['runsDetail', arg ?? null, qs(query)]);
routes.banks = (arg, query) => calls.push(['banks', null, qs(query)]);
routes.settings = (arg, query) => calls.push(['settings', null, qs(query)]);

const results = [];
const routeCases = [
  ['#/dashboard', 'dashboard', null, null],
  ['#/', 'dashboard', null, null],
  ['#/runs', 'runs', null, null],
  ['#/runs/', 'runs', null, null],
  ['#/runs/3', 'runsDetail', '3', null],
  ['#/runs/3?tab=probes', 'runsDetail', '3', 'tab=probes'],
  ['#/runs?limit=5', 'runs', null, 'limit=5'],
  ['#/runs?target_id=205&runs_page=3&runs_size=50', 'runs', null, 'target_id=205&runs_page=3&runs_size=50'],
  ['#/runs/3?target_id=9999&runs_page=2', 'runsDetail', '3', 'target_id=9999&runs_page=2'],
  ['#/targets?instance_id=1&enabled=false', 'targets', null, 'instance_id=1&enabled=false'],
  ['#/targets', 'targets', null, null],
  ['#/no-such-view', 'dashboard', null, null],
];
for (const [hash, wantName, wantArg, wantQuery] of routeCases) {
  calls.length = 0;
  location.hash = hash;
  route();
  const got = calls[0] || null;
  const ok = !!got && got[0] === wantName && got[1] === wantArg && got[2] === wantQuery;
  results.push({ kind: 'route', hash, got, want: [wantName, wantArg, wantQuery], ok });
}

const catalog = {
  ids: new Set(['iq', 'injection']),
  titles: new Map([['iq', '智力检测'], ['injection', '注入检测']]),
};
const suiteCases = [
  ['["panel_sync","iq","injection","ghost_check"]', catalog, '智力检测 · 注入检测'],
  ['["panel_sync","billing","iq"]', catalog, '智力检测'],
  ['["panel_sync","ghost_check"]', catalog, '未记录'],
  ['["panel_sync","ghost_check"]', null, 'ghost_check'],
  ['["panel_sync"]', null, '未记录'],
  ['not-json', null, '未记录'],
  ['["iq","iq"]', catalog, '智力检测 · 智力检测'],
];
for (const [raw, cat, want] of suiteCases) {
  const got = suiteLabel(raw, cat, 8);
  results.push({ kind: 'suite', suite: raw, got, want, ok: got === want });
}

console.log(JSON.stringify({ results }));
process.exitCode = results.every((r) => r.ok) ? 0 : 1;
"""


@pytest.mark.skipif(NODE is None, reason="本机没有 node，跳过 JS 行为校验")
def test_js_router_and_suite_behavior(src, tmp_path):
    m = re.search(r"/\* -+ router \*/(?P<body>.*?)/\* -+ dashboard \*/", src, re.S)
    assert m, "抽取 router 片段失败"
    router = m.group("body")
    m = re.search(r"(?P<body>const SUITE_SENTINELS.*?)(?=\nconst fmtDuration)", src, re.S)
    assert m, "抽取套件过滤片段失败"
    suite = m.group("body")
    m = re.search(r"const safeJson = [^\n]*", src)
    assert m, "抽取 safeJson 失败"

    harness = HARNESS_TEMPLATE.replace("{router}", m.group(0) + "\n" + router).replace("{suite}", suite)
    script = tmp_path / "spa_router_harness.js"
    script.write_text(harness, encoding="utf-8")
    proc = subprocess.run([NODE, str(script)], capture_output=True, text=True, encoding="utf-8")
    out = (proc.stdout or "").strip().splitlines()
    assert proc.returncode == 0 and out, f"node harness 失败：\nstdout={proc.stdout}\nstderr={proc.stderr}"
    results = json.loads(out[-1])["results"]
    bad = [r for r in results if not r["ok"]]
    assert not bad, "路由/套件行为断言失败：\n" + "\n".join(json.dumps(b, ensure_ascii=False) for b in bad)
