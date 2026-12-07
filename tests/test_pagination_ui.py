from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_JS = ROOT / "aichecker" / "web" / "static" / "app.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_pagination_helpers_execute_in_node(tmp_path: pathlib.Path):
    """Run the actual pure pagination helpers extracted from app.js in Node."""
    source = APP_JS.read_text(encoding="utf-8")
    match = re.search(
        r"/\* PAGINATION_HELPERS_BEGIN \*/(?P<body>.*?)/\* PAGINATION_HELPERS_END \*/",
        source,
        re.S,
    )
    assert match, "app.js 缺少可执行分页 helper 标记"
    helper = match.group("body")
    script = f"""
{helper}
const results = [];
const old = normalizePagedResponse({{items: [1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25]}}, 'items', 2, 10);
results.push({{kind:'old', ok: old.page === 2 && old.pages === 3 && old.total === 25 && old.items[0] === 11 && old.items[9] === 20}});
const paged = normalizePagedResponse({{items: [21,22,23,24,25], total: 25, page: 3, page_size: 10, pages: 3}}, 'items', 999, 10);
results.push({{kind:'server-clamp', ok: paged.server === true && paged.page === 3 && paged.pages === 3 && paged.items.length === 5}});
const empty = normalizePagedResponse({{items: [], total: 0, page: 1, page_size: 20, pages: 1}}, 'items', 99, 20);
results.push({{kind:'empty', ok: empty.page === 1 && empty.pages === 1 && empty.total === 0}});
const numbered = visiblePageNumbers(6, 12);
results.push({{kind:'numbers', ok: numbered[0] === 1 && numbered[numbered.length - 1] === 12 && numbered.includes('…') && numbered.includes(6)}});
console.log(JSON.stringify(results));
process.exitCode = results.every((item) => item.ok) ? 0 : 1;
"""
    script_path = tmp_path / "pagination_helpers.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE, str(script_path)], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, f"Node 分页 helper 执行失败：\nstdout={proc.stdout}\nstderr={proc.stderr}"
    rows = json.loads(proc.stdout.strip().splitlines()[-1])
    assert all(row["ok"] for row in rows), rows


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_pagination_events_preserve_page_size(tmp_path):
    source = APP_JS.read_text(encoding="utf-8")
    helpers = source.split("/* PAGINATION_HELPERS_BEGIN */")[1].split("/* PAGINATION_HELPERS_END */")[0]
    binding = source[source.index("function bindPagination("):source.index("async function fetchAllPages(")]
    script = helpers + binding + """
const assert = require('node:assert/strict');
const calls = [];
const size = { value: '50' }, jump = { value: '7' }, current = { textContent: '3' };
const handlers = {};
const box = {
  addEventListener: (name, fn) => { handlers[name] = fn; },
  querySelector: selector => selector === '[data-page-size]' ? size : selector === '[data-page-jump]' ? jump : current,
};
const root = { querySelector: () => box };
bindPagination(root, 'test', (page, count) => calls.push([page, count]));
function click(dataset, disabled = false) {
  handlers.click({ target: { closest: () => ({ dataset, disabled }) }, preventDefault() {} });
}
click({ pageAction: 'next' });
click({ pageNumber: '2' });
click({ pageAction: 'prev' }, true);
click({ pageAction: 'jump' });
jump.onkeydown({ key: 'Enter', preventDefault() {} });
size.value = '10'; size.onchange();
assert.deepEqual(calls, [[4,50], [2,50], [7,50], [7,50], [1,10]]);
console.log('pagination events passed');
"""
    script_path = tmp_path / "pagination_events.cjs"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE, str(script_path)], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_report_cards_remove_billing_and_add_pelican_only_when_present(tmp_path):
    source = APP_JS.read_text(encoding="utf-8")
    helpers = source[source.index("const REPORT_CARD_IDS"):source.index("function displayNumber(")]
    script = helpers + """
const assert = require('node:assert/strict');
const hasBilling = (summary, results) => reportCardItems(summary, results).some(item => item.checkId === 'billing');
assert.equal(hasBilling({}, []), false);
const card = { check_id: 'billing', value: 5, unit: '%', status: 'warn' };
assert.equal(hasBilling({ cards: [card] }, []), false);
assert.equal(hasBilling({ cards: [card], cancelled_checks: [{ check_id: 'billing' }] }, []), false);
assert.equal(hasBilling({}, [{ check_id: 'billing', display: card }]), false);
const hasPelican = (summary, results = []) => reportCardItems(summary, results).some(item => item.checkId === 'pelican');
assert.equal(hasPelican({}), false);
assert.equal(hasPelican({ cards: [{ check_id: 'pelican', value: 99 }] }), true);
assert.equal(hasPelican({}, [{ check_id: 'pelican', metrics: { generated: true } }]), true);
const fromSummary = reportCardItems({ checks: [{ check_id: 'pelican', metrics: { generated: true } }] }).find(item => item.checkId === 'pelican');
assert.equal(fromSummary.result.metrics.generated, true);
assert.equal(hasPelican({ cards: [{ check_id: 'pelican' }], cancelled_checks: [{ check_id: 'pelican' }] }), false);
assert.equal(reportCardItems({}).length, 5);
console.log('retired billing and optional pelican cards passed');
"""
    path = tmp_path / "billing_cards.cjs"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_target_checkbox_markup_uses_real_ascii_checkbox_attributes():
    """Guard the rendered target table against curly quote regressions."""
    source = APP_JS.read_text(encoding="utf-8")
    target = source[source.index("async function renderTargets"):source.index("async function runCoreForTarget")]
    assert '<input type="checkbox" data-sel=' in target
    assert '<input type="checkbox" id="tg-all"' in target
    assert 'aria-label="选择目标 ' in target
    assert 'type=”checkbox”' not in target and 'data-sel=”' not in target
    # Let Node execute the same source-level assertions so this is not only a
    # Python string check in environments where the browser is unavailable.
    script = "const source = process.argv[1]; if (!source.includes('<input type=\\\"checkbox\\\" data-sel=')) process.exit(1); if (source.includes('type=”checkbox”')) process.exit(2);"
    proc = subprocess.run([NODE, "-e", script, target], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr


def _node_case(tmp_path, name, script):
    path = tmp_path / (name + ".cjs")
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def _history_helpers(source):
    pagination = source.split("/* PAGINATION_HELPERS_BEGIN */")[1].split("/* PAGINATION_HELPERS_END */")[0]
    urls = source[source.index("function currentHashQuery("):source.index("function renderPagination(")]
    fetch_all = source[source.index("async function fetchAllPages("):source.index("function requestHeaders(")]
    history = source[source.index("function runTargetId("):source.index("const runsTable =")]
    list_ui = source[source.index("let runListRequestSerial"):source.index("routes.runsDetail =")]
    parse = source[source.index("function parseHash("):source.index("// hash 名 →")]
    escape = source[source.index("const esc ="):source.index("const fmtTs =")]
    mask = source[source.index("function maskSecrets("):source.index("function redactSecrets(")]
    return pagination + urls + fetch_all + history + list_ui + parse + escape + mask


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_target_history_all_pages_url_state_and_stale_requests(tmp_path):
    source = APP_JS.read_text(encoding="utf-8")
    script = "const routes = {};\n" + _history_helpers(source) + r"""
const assert = require('node:assert/strict');
let activeRouteToken = 1;
const location = { hash: '#/runs?target_id=205&runs_page=2&runs_size=10&token=fixture', search: '' };
const history = { replaceState: (_a, _b, url) => { location.hash = url; } };
const elements = Object.fromEntries(['#runs', '#runs-target', '#runs-target-note'].map(id => [id, { innerHTML: '', textContent: '' }]));
const $ = id => elements[id];
const runsTable = (items, _catalog, context) => JSON.stringify({ items, target: runTargetId(context.query) });
const renderPagination = () => '';
let pageHandler;
const bindPagination = (_root, _scope, handler) => { pageHandler = handler; };
const loadCheckCatalog = async () => null;
const targets = Array.from({ length: 205 }, (_, i) => ({ id: i + 1, name: 'same name <b>', model: 'model-' + (i + 1), api_key: 'NEVER-RENDER-KEY', base_url: 'NEVER-RENDER-ENDPOINT' }));
const calls = [];
let targetFailure = false, deferred = false;
const pending = new Map();
const response = id => ({ runs: id === '9999' ? [] : [{ id: 'result-' + id, target_id: id }], total: id === '9999' ? 0 : 80, page: 1, page_size: 10, pages: id === '9999' ? 1 : 8 });
async function api(path) {
  const url = new URL(path, 'http://fixture.invalid'); calls.push(url);
  if (url.pathname === '/api/targets') {
    if (targetFailure) throw new Error('catalog unavailable');
    const page = Number(url.searchParams.get('page'));
    return { targets: targets.slice((page - 1) * 100, page * 100), page, page_size: 100, total: 205, pages: 3 };
  }
  assert.equal(url.pathname, '/api/runs');
  const id = url.searchParams.get('target_id');
  if (deferred) return new Promise(resolve => pending.set(id, resolve));
  return { ...response(id), page: Number(url.searchParams.get('page')), page_size: Number(url.searchParams.get('page_size')) };
}
(async () => {
  await renderRunsList(1, currentHashQuery());
  assert.deepEqual(calls.filter(x => x.pathname === '/api/targets').map(x => x.searchParams.get('page')), ['1','2','3']);
  assert.equal((elements['#runs-target'].innerHTML.match(/<option /g) || []).length, 206);
  assert.match(elements['#runs-target'].innerHTML, /value="205" selected>#205 same name &lt;b&gt; \/ model-205/);
  assert.doesNotMatch(elements['#runs-target'].innerHTML, /NEVER-RENDER/);
  assert.equal(JSON.parse(elements['#runs'].innerHTML).target, '205');

  const href = detailHref(8, { scope: 'runs', query: currentHashQuery() });
  const detailQuery = parseHash(href).query;
  assert.equal(detailQuery.get('target_id'), '205');
  assert.equal(detailQuery.get('runs_page'), '2');
  assert.equal(detailQuery.get('token'), 'fixture');
  assert.equal(parseHash(detailBackHref(detailQuery)).query.get('target_id'), '205');
  assert.equal(parseHash(detailBackHref(detailQuery)).query.get('runs_size'), '10');
  assert.equal(parseHash(detailBackHref(detailQuery)).query.get('token'), 'fixture');

  pageHandler(3, 50);
  await new Promise(setImmediate);
  assert.equal(currentHashQuery().get('target_id'), '205');
  assert.equal(currentHashQuery().get('runs_page'), '3');
  assert.equal(currentHashQuery().get('runs_size'), '50');
  await applyRunTargetFilter('9999');
  assert.equal(currentHashQuery().get('runs_page'), '1');
  assert.equal(currentHashQuery().get('runs_size'), '50');
  assert.equal(currentHashQuery().get('target_id'), '9999');
  assert.match(elements['#runs-target'].innerHTML, /value="9999" selected>.*目标已删除或不可用/);
  assert.deepEqual(JSON.parse(elements['#runs'].innerHTML).items, []);
  assert.equal(calls.filter(x => x.pathname === '/api/runs').at(-1).searchParams.get('target_id'), '9999');

  targetFailure = true;
  await renderRunsList(1); // refresh preserves a deleted selection even when target listing fails
  assert.equal(currentHashQuery().get('target_id'), '9999');
  assert.match(elements['#runs-target'].innerHTML, /value="9999" selected/);
  assert.match(elements['#runs-target-note'].textContent, /不会切回全部/);
  targetFailure = false;
  await applyRunTargetFilter('');
  assert.equal(currentHashQuery().has('target_id'), false);
  assert.equal(calls.filter(x => x.pathname === '/api/runs').at(-1).searchParams.has('target_id'), false);

  deferred = true;
  location.hash = '#/runs?target_id=1';
  const first = renderRunsList(1);
  location.hash = '#/runs?target_id=2';
  const second = renderRunsList(1);
  pending.get('2')(response('2')); await second;
  pending.get('1')(response('1')); await first;
  assert.equal(JSON.parse(elements['#runs'].innerHTML).target, '2');
  assert.equal(JSON.parse(elements['#runs'].innerHTML).items[0].id, 'result-2');
  location.hash = '#/runs?target_id=3';
  const navigated = renderRunsList(1);
  activeRouteToken = 2;
  elements['#runs'].innerHTML = 'another route';
  pending.get('3')(response('3')); await navigated;
  assert.equal(elements['#runs'].innerHTML, 'another route');
  console.log('target history pagination, deleted IDs, refresh and races passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    _node_case(tmp_path, "target_history", script)


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_passive_css_and_pelican_generation_have_no_quality_score(tmp_path):
    source = APP_JS.read_text(encoding="utf-8")
    css = source.split("/* PASSIVE_HTML_BEGIN */")[1].split("function sanitizePassiveHtml(")[0]
    pelican = source[source.index("function pelicanMetrics("):source.index("/* PASSIVE_HTML_BEGIN */")]
    escape = source[source.index("const esc ="):source.index("const fmtTs =")]
    mask = source[source.index("function maskSecrets("):source.index("function redactSecrets(")]
    status = source[source.index("const statusPill ="):source.index("const sevPill =")]
    script = css + pelican + escape + mask + status + r"""
const assert = require('node:assert/strict');
for (const value of [
  '@import "https://invalid.test/a.css";', '@im/**/port "//invalid.test/a";',
  '.x{background:url(https://invalid.test/a)}', '.x{background:u/**/rl(//invalid.test/a)}',
  '.x{background:URL( /outside )}', '.x{background:u\\72l(https://invalid.test/a)}',
  '.x{background:image-set("https://invalid.test/a" 1x)}', '@font-face{src:url(//invalid.test/font)}',
  '.x{behavior: url(x)}', '.x{width:expression(alert(1))}', '</style><script>bad()</script>',
]) assert.equal(passiveCss(value), '', value);
assert.equal(passiveCss('@keyframes spin {to{transform:rotate(360deg)}} .x{animation:spin 2s linear infinite}').includes('@keyframes'), true);
assert.equal(passiveCss('.x{fill:url(#gradient)}'), '.x{fill:url(#gradient)}');
assert.equal(passiveImage('https://invalid.test/a.png'), '');
assert.equal(passiveImage('data:image/svg+xml;base64,PHN2Zz4='), '');
assert.equal(passiveImage('data:image/png;base64,aGVsbG8='), 'data:image/png;base64,aGVsbG8=');
const result = { check_id: 'pelican', display: { value: 97, unit: '/100' }, metrics: {
  score: 97, generated: true, requires_scripts: true, manual_visual_review: true,
  structure: { html: true, svg: true, no_code_fences: true, no_external_resources: false, complete: true },
  artifact: { id: 7, bytes: 512, sha256: 'a'.repeat(64), available: true },
} };
for (const html of [pelicanResultCard(result), pelicanOverviewCard(result)]) {
  assert.match(html, /生成与结构检查/); assert.match(html, /已生成/);
  assert.match(html, /无外部资源<\/span><b>否/);
  assert.doesNotMatch(html, /97|\/100|质量评分|动画通过|响应式通过/);
}
const html = pelicanResultCard(result);
assert.match(html, /data-artifact-id="7"/);
assert.match(html, /不执行 JavaScript/);
assert.doesNotMatch(pelicanResultCard({ metrics: { generated: false } }), /data-artifact-id=/);
assert.doesNotMatch(pelicanResultCard({ metrics: { artifact: { id: '../7', available: true } } }), /data-artifact-id=/);
const incomplete = { ...result, status: 'inconclusive', summary: 'stream_incomplete <not-markup>', metrics: { ...result.metrics, stream_complete: false, finish_reason: 'output_token_limit' } };
for (const card of [pelicanResultCard(incomplete), pelicanOverviewCard(incomplete, { status: 'pass', detail: 'stale' })]) {
  assert.match(card, /证据不足/); assert.match(card, /stream_incomplete &lt;not-markup&gt;/);
  assert.match(card, /output_token_limit/); assert.match(card, /输出完整：否/);
  assert.match(card, /已生成/); // generation and completion are separate facts
}
console.log('passive CSS and score-free pelican rendering passed');
"""
    _node_case(tmp_path, "pelican_display", script)


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_artifact_lazy_source_download_preview_stop_and_navigation(tmp_path):
    source = APP_JS.read_text(encoding="utf-8")
    controls = source[source.index("function stopArtifactPreviews("):source.index("// 探测台账：")]
    headers = source[source.index("function requestHeaders("):source.index("let pendingApiCalls")]
    mask = source[source.index("function maskSecrets("):source.index("function redactSecrets(")]
    script = controls + headers + mask + r"""
const assert = require('node:assert/strict');
let activeRouteToken = 1, currentRunId = '4';
const location = { search: '', hash: '#/runs/4?token=fixture-token' };
class Element {
  constructor() { this.hidden = true; this.disabled = false; this.textContent = ''; this.children = []; this.attrs = {}; this.isConnected = true; }
  setAttribute(name, value) { this.attrs[name] = value; }
  set innerHTML(value) { throw new Error('model output must not enter parent innerHTML'); }
  replaceChildren(...children) { this.children = children; if (children[0]) assert.equal(children[0].attrs.sandbox, ''); }
  appendChild(child) { this.children.push(child); }
  click() { downloads.push([this.href, this.download]); }
  remove() {}
}
const downloads = [], revoked = [], fetches = [], apiCalls = [];
const document = { createElement: () => new Element(), body: new Element() };
URL.createObjectURL = blob => { assert.equal(blob, originalBlob); return 'blob:fixture'; };
URL.revokeObjectURL = url => revoked.push(url);
const setTimeout = fn => fn();
const originalBlob = { exactOriginal: true };
async function fetch(url, options) { fetches.push([url, options]); return { ok: true, blob: async () => originalBlob }; }
const raw = '<!doctype html><script>parent.compromised=true</script><p>api_key=keep-original Bearer unchanged-token</p>';
const item = { id: 7, run_id: 4, check_id: 'pelican', media_type: 'text/html; charset=utf-8', filename: 'pelican.html', content: raw };
let resolveApi, deferApi = false, mismatch = false;
async function api(path) {
  apiCalls.push(path);
  if (deferApi) return new Promise(resolve => { resolveApi = resolve; });
  return { artifact: mismatch ? { ...item, run_id: 5 } : item };
}
const sanitized = [];
function sanitizePassiveHtml(value) { sanitized.push(value); return '<!doctype html>passive fixture'; }
function fixture() {
  const box = new Element(); box.dataset = { artifactId: '7' };
  const keys = ['code','preview','status','stop','source','show','download'];
  const nodes = Object.fromEntries(keys.map(key => [key, new Element()]));
  box.querySelector = selector => nodes[selector.match(/data-artifact-(\w+)/)[1]];
  const root = { querySelectorAll: () => [box] };
  bindArtifactControls(root, '4', activeRouteToken);
  return { box, nodes };
}
(async () => {
  assert.throws(() => artifactPath('../4', 7));
  assert.throws(() => artifactPath(4, '7/elsewhere'));
  assert.throws(() => validateArtifact({ artifact: { ...item, id: 8 } }, 4, 7));
  assert.throws(() => validateArtifact({ artifact: { ...item, check_id: 'other' } }, 4, 7));
  const { nodes } = fixture();
  assert.equal(apiCalls.length, 0); // no eager source load
  await nodes.source.onclick();
  assert.equal(nodes.code.textContent, raw);
  assert.equal(nodes.code.hidden, false);
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0], '/api/runs/4/artifacts/7');
  await nodes.show.onclick();
  assert.equal(apiCalls.length, 1); // lazy shared cache
  assert.equal(sanitized[0], raw);
  const frame = nodes.preview.children[0];
  assert.equal(frame.attrs.sandbox, '');
  assert.equal(frame.attrs.referrerpolicy, 'no-referrer');
  assert.equal(frame.srcdoc, '<!doctype html>passive fixture');
  nodes.stop.onclick();
  assert.equal(nodes.preview.children.length, 0);
  assert.equal(nodes.stop.hidden, true);
  await nodes.download.onclick();
  assert.equal(fetches[0][0], '/api/runs/4/artifacts/7/download');
  assert.equal(fetches[0][1].credentials, 'same-origin');
  assert.equal(fetches[0][1].headers.Authorization, 'Bearer fixture-token');
  assert.deepEqual(downloads, [['blob:fixture', 'pelican.html']]);
  assert.deepEqual(revoked, ['blob:fixture']);

  deferApi = true;
  const stopped = fixture();
  const pendingPreview = stopped.nodes.show.onclick();
  stopped.nodes.stop.onclick();
  resolveApi({ artifact: item }); await pendingPreview;
  assert.equal(stopped.nodes.preview.children.length, 0);
  const navigated = fixture();
  const pendingSource = navigated.nodes.source.onclick();
  activeRouteToken++; currentRunId = '5';
  resolveApi({ artifact: item }); await pendingSource;
  assert.equal(navigated.nodes.code.textContent, '');
  assert.equal(navigated.nodes.code.hidden, true);

  activeRouteToken++; currentRunId = '4'; deferApi = false; mismatch = true;
  const rejected = fixture();
  await rejected.nodes.source.onclick();
  assert.equal(rejected.nodes.code.textContent, '');
  assert.match(rejected.nodes.status.textContent, /不匹配/);
  mismatch = false;
  await rejected.nodes.source.onclick(); // failure is retryable
  assert.equal(rejected.nodes.code.textContent, raw);
  console.log('lazy artifacts, exact source, authenticated download and stale UI guards passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    _node_case(tmp_path, "artifact_controls", script)
