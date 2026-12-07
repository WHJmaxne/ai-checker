from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "aichecker" / "web" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
CSS = (STATIC / "style.css").read_text(encoding="utf-8")


def test_core_preset_and_budget_are_the_default():
    assert "CORE_SUITE = ['fingerprint', 'injection', 'token_audit', 'cache', 'iq']" in APP
    assert "核心检测（5 项）" in APP and "执行 5 类上游检测" in APP
    assert "默认运行核心 6 项" not in APP
    assert "<span class=\"core-chip\">隐藏计费</span>" not in APP
    assert "max_requests: 80" in APP
    assert "api('/api/presets')" in APP
    assert "一键核心检测" in APP
    assert "进阶自定义检测" in APP


def test_results_use_numeric_display_contract_and_explicit_statuses():
    for term in ("overall_status", "conclusion", "coverage", "display", "summary?.cards", "estimated", "reportRowsHtml", "reportCardItems", "compactRunMetrics"):
        assert term in APP
    for label in ("未见异常", "发现异常", "检测到差异", "证据不足", "未完成", "未测", "无法估算", "行为指纹匹配率"):
        assert label in APP
    assert "需复核" not in APP
    for legacy in ("overall_score", "risk_grade", "r.score", "r.confidence", "r.metrics", "查看证据字段"):
        assert legacy not in APP
    assert "不会用 0 分冒充通过" in APP
    assert "data-weight" not in APP and "权重" not in APP
    assert "summary?.conclusion" in APP and "s.coverage" in APP
    assert "short(detail" in APP


def test_cancelled_checks_get_no_empty_card_in_the_overview():
    """A cancelled check (no data source) must not leave a "未测" placeholder card."""
    assert "cancelledCheckIds" in APP
    assert "cancelled_checks" in APP
    assert "REPORT_CARD_IDS.filter((checkId) => !cancelled.has(checkId))" in APP


def test_row_unit_never_leaks_into_text_values():
    """A text row like "第 2 轮" must not inherit the card's "%" unit."""
    assert "rowValueIsNumeric" in APP
    assert "rowUnitForDisplay" in APP
    assert "if (!rowValueIsNumeric(row)) return '';" in APP


def test_pagination_contract_is_present_and_unified():
    for term in (
        "PAGE_SIZES = [10, 20, 50, 100]", "DEFAULT_PAGE_SIZE = 20",
        "normalizePagedResponse", "paginateItems", "renderPagination",
        "bindPagination", "pageState", "updatePageUrl", "pagedUrl",
        "fetchAllPages", "data-page-size", "data-page-jump",
    ):
        assert term in APP
    for scope in ("dash_runs", "dash_findings", "targets", "instances", "runs",
                  "run_results", "run_findings", "run_probes", "banks", "checks",
                  "accounts", "channels", "logs"):
        assert f"'{scope}'" in APP, f"缺少独立分页状态 scope: {scope}"
    assert "include_records=false" in APP
    assert "/api/runs/${id}/findings" in APP and "/api/runs/${id}/probes" in APP
    assert "全选本页" in APP and "全选筛选结果" in APP
    assert "窗口之外的日志未读取，不称为全量" in APP


def test_existing_target_management_and_deep_links_remain_available():
    for feature in (
        "TARGET_FILTER_FIELDS", "history.replaceState", "/api/targets/bulk_toggle",
        "method: 'PATCH'", "method: 'DELETE'", "/api/schedules",
        "/api/instances/${id}/sync", "accounts_targets", "/api/instances/${id}/accounts",
        "parseHash", "#/runs/${res.run_id}",
    ):
        assert feature in APP
    for view in ("dashboard", "discovery", "targets", "runs", "banks", "settings"):
        assert f'data-view="{view}"' in HTML


def test_running_status_cancellation_evidence_and_sensitive_data_controls():
    for feature in (
        "/api/runs/${id}/progress", "/api/runs/${id}/cancel", "setInterval", "runRefreshBusy",
        "aria-valuenow", "<details", "const esc =", "redactSecrets", "maskSecrets",
        "associateLabels", "Escape", "role=\"dialog\"", "aria-live=\"polite\"",
        "requestHeaders", "downloadRunExport", "p.ttft_ms", "p.reported_cache_read",
    ):
        assert feature in APP or feature in HTML
    assert "payload" in APP  # request bodies are omitted from the evidence ledger
    assert ".sidebar.open" in CSS
    assert "prefers-reduced-motion" not in CSS or "transition" in CSS


def test_history_filter_and_passive_pelican_artifact_contract():
    for term in (
        "历史记录", "runTargetId", "targetHistoryHref", "runTargetOptions",
        "fetchAllPages('/api/targets', 'targets')", "applyRunTargetFilter",
        "query.set('runs_page', '1')", "目标已删除或不可用",
        "OPTIONAL_REPORT_CARD_IDS = ['pelican']", "pelicanResultCard", "pelicanStructureHtml",
        "data-artifact-source", "data-artifact-download", "data-artifact-stop",
        "code.textContent = item.content", "sanitizePassiveHtml", "stopArtifactPreviews",
        "frame.setAttribute('sandbox', '')", "frame.setAttribute('referrerpolicy', 'no-referrer')",
        "default-src 'none'", "style-src 'unsafe-inline'", "img-src data:", "font-src data:",
        "base-uri 'none'", "form-action 'none'", "frame-src 'none'", "object-src 'none'",
        "生成与结构检查", "不评定画面质量", "不执行 JavaScript",
    ):
        assert term in APP
    assert "code.innerHTML" not in APP
    assert ".artifact-frame" in CSS


def test_dashboard_and_responsive_accessibility_shell():
    assert "检测目标" in HTML
    assert "主导航" in HTML
    assert "skip-link" in HTML
    assert "@media(max-width:680px)" in CSS
    assert "label[for" in APP
    assert "modalReturnFocus" in APP
