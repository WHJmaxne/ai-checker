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
def test_billing_card_requires_a_real_non_cancelled_result(tmp_path):
    source = APP_JS.read_text(encoding="utf-8")
    helpers = source[source.index("const REPORT_CARD_IDS"):source.index("function displayNumber(")]
    script = helpers + """
const assert = require('node:assert/strict');
const hasBilling = (summary, results) => reportCardItems(summary, results).some(item => item.checkId === 'billing');
assert.equal(hasBilling({}, []), false);
const card = { check_id: 'billing', value: 5, unit: '%', status: 'warn' };
assert.equal(hasBilling({ cards: [card] }, []), true);
assert.equal(hasBilling({ cards: [card], cancelled_checks: [{ check_id: 'billing' }] }, []), false);
assert.equal(hasBilling({}, [{ check_id: 'billing', display: card }]), true);
console.log('billing card visibility passed');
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
