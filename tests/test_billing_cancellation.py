"""Retired billing checks disappear without deleting historical audit records."""
from __future__ import annotations

from copy import deepcopy
import json
import time

import pytest

from aichecker.checks import (
    Check, REGISTRY, RETIRED_CHECK_IDS, all_checks, default_suite, get_check,
)
from aichecker.config import Config, DEFAULTS
from aichecker.engine.chanshui import chanshui_report
from aichecker.engine.presets import COST_PATROL_SUITE, DEFAULT_SUITE, FULL_SUITE, get_presets
from aichecker.engine.reporting import public_result, public_run
from aichecker.engine.runner import Engine
from aichecker.models import CheckStatus
from aichecker.store import Store


def history(billing, *, status="done", error=None, cancelled=None):
    return {
        "id": 154, "target_id": 1, "status": status, "error": error,
        "suite": ["panel_sync", "fingerprint", "billing"],
        "summary": {
            "status": status, "overall_status": "fail",
            "conclusion": "旧账单对账未通过。",
            "checks": [{"check_id": "fingerprint", "status": "pass",
                        "summary": "行为探针已完成。", "metrics": {}}, billing],
            "cancelled_checks": cancelled or [],
            "requests_used": 7, "tokens_used": 120,
        },
    }


def test_catalogs_and_defaults_retire_billing_and_keep_pelican_opt_in():
    assert RETIRED_CHECK_IDS == frozenset({"billing"})
    assert get_check("billing") is None
    assert "billing" not in REGISTRY
    assert {check.check_id for check in all_checks()} == set(FULL_SUITE)
    assert len(FULL_SUITE) == 20
    assert default_suite() == list(DEFAULT_SUITE) == [
        "fingerprint", "injection", "token_audit", "cache", "iq",
    ]
    assert COST_PATROL_SUITE == ("injection", "token_audit", "cache")
    assert get_check("pelican") is not None
    assert "pelican" not in default_suite()
    assert all("billing" not in item["suite"] for item in get_presets())
    assert "billing" not in DEFAULTS["checks"]
    assert "billing" not in DEFAULTS
    assert DEFAULTS["checks"]["pelican"]["max_tokens"] == 16384


@pytest.mark.parametrize("status", ["pass", "warn", "fail", "error", "skipped", "inconclusive"])
@pytest.mark.parametrize("encoded", [False, True])
def test_all_historical_billing_results_are_filtered_without_mutation(status, encoded):
    # Real positive logs/findings must be retired too, not just zero-log skips.
    billing = {"check_id": "billing", "status": status, "summary": "实际扣费异常。",
               "metrics": {"panel_logs": {"total": 9},
                           "reconciliation": {"charged_quota_matched": 100},
                           "log_self_consistency": [{"ratio": 3}]},
               "findings": [{"check_id": "billing", "title": "实际扣费高于应计费用"}]}
    raw = history(billing, status="partial" if status == "skipped" else "done",
                  cancelled=[{"check_id": "billing", "title": "旧账单", "reason": "无日志"}])
    if encoded:
        raw["suite"] = json.dumps(raw["suite"])
        raw["summary"] = json.dumps(raw["summary"])
    before = deepcopy(raw)
    report = public_run(raw)
    summary = report["summary"]
    assert raw == before
    assert report["suite"] == ["fingerprint"]
    assert report["status"] == "done"
    assert summary["overall_status"] == "pass"
    assert summary["coverage"] == {
        "known": True, "requested": 1, "completed": 1, "errors": 0, "skipped": 0, "missing": 0,
    }
    assert [row["check_id"] for row in summary["checks"]] == ["fingerprint"]
    assert [row["check_id"] for row in summary["cards"]] == ["fingerprint"]
    assert summary["cancelled_checks"] == []
    assert "billing" not in json.dumps(report)
    assert summary["requests_used"] == 7 and summary["tokens_used"] == 120
    assert public_run(report) == report
    compatible = chanshui_report(raw)
    assert compatible["suite"] == ["fingerprint"]
    assert compatible["overall_status"] == "pass"
    assert compatible["coverage"] == summary["coverage"]
    assert "billing" not in json.dumps(compatible)


def test_retired_only_historical_run_is_inconclusive_not_pass():
    raw = {"id": 7, "suite": ["panel_sync", "billing"], "status": "done",
           "summary": {"overall_status": "pass", "checks": [
               {"check_id": "billing", "status": "pass"}]}}
    for report in (public_run(raw)["summary"], chanshui_report(raw)):
        assert report["overall_status"] == "inconclusive"
        assert report["coverage"] == {
            "known": True, "requested": 0, "completed": 0, "errors": 0, "skipped": 0, "missing": 0,
        }
        assert "没有剩余检测结果" in report["conclusion"]
    assert public_run(raw)["summary"]["checks"] == []
    assert public_run(public_run(raw)) == public_run(raw)


@pytest.mark.parametrize("status,error", [
    ("failed", "run interrupted"), ("canceled", "用户取消"),
    ("failed", "请求预算已耗尽，结果不完整。"), ("failed", None),
])
def test_retirement_never_hides_unrelated_incomplete_lifecycle(status, error):
    report = public_run(history({"check_id": "billing", "status": "error"},
                                status=status, error=error))
    assert report["status"] == status
    assert report["summary"]["overall_status"] == "error"
    assert report["summary"]["error"] == error


@pytest.mark.parametrize("error", ["检测未完整执行：billing", "检测项被配置禁用：billing",
                                   "unknown check: billing"])
def test_retired_only_execution_error_does_not_poison_remaining_results(error):
    report = public_run(history({"check_id": "billing", "status": "error"},
                                status="failed", error=error))
    assert report["status"] == "done"
    assert report["error"] is None
    assert report["summary"]["overall_status"] == "pass"
    assert report["summary"]["error"] is None


def test_retirement_preserves_other_failures_missing_coverage_and_billing_categories():
    raw = history({"check_id": "billing", "status": "fail"})
    raw["suite"].append("token_audit")
    raw["summary"]["checks"][0]["status"] = "fail"
    raw["summary"]["checks"][0]["findings"] = [
        {"check_id": "token_audit", "category": "billing", "title": "用量差异"},
        {"check_id": "billing", "category": "billing", "title": "旧对账"},
    ]
    summary = public_run(raw)["summary"]
    assert summary["overall_status"] == "error"
    assert summary["coverage"]["requested"] == 2 and summary["coverage"]["missing"] == 1
    assert summary["checks"][0]["status"] == "fail"
    assert summary["checks"][0]["findings"] == [
        {"check_id": "token_audit", "category": "billing", "title": "用量差异"}]
    raw["suite"].remove("token_audit")
    assert public_run(raw)["summary"]["overall_status"] == "fail"
    assert public_result({"check_id": "billing", "status": "fail"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", [["billing"], ["panel_sync", "billing"],
                                   ["fingerprint", "panel_sync", "billing"]])
async def test_engine_strips_retired_saved_suites_without_fallback(tmp_path, monkeypatch, suite):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "engine.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data)
    store = Store(cfg)
    target_id = store.add_target(name="manual", base_url="http://127.0.0.1:1", model="test")
    called = []

    class LocalCheck(Check):
        check_id = "fingerprint"
        title = "local"

        async def run(self, ctx):
            called.append(self.check_id)
            return self.result(CheckStatus.PASS, None, 1, "完成。", {}, [], time.perf_counter(), ctx)

    class RetiredCheck(Check):
        check_id = "billing"

        async def run(self, ctx):
            raise AssertionError("retired checks must never execute")

    monkeypatch.setitem(REGISTRY, "fingerprint", LocalCheck)
    # Even a stale extension re-inserting the retired ID cannot execute it.
    monkeypatch.setitem(REGISTRY, "billing", RetiredCheck)
    assert get_check("billing") is None
    engine = Engine(cfg, store)
    run_id = await engine.run_and_wait(target_id, suite, poll_s=0.005)
    row = store.get_run(run_id)
    expected = ["fingerprint"] if "fingerprint" in suite else []
    assert row["suite"] == called == expected
    assert [r["check_id"] for r in store.list_results(run_id)] == expected
    assert row["summary"]["coverage"]["requested"] == len(expected)
    assert not row["summary"]["cancelled_checks"]
    assert row["requests_used"] == 0
    if expected:
        assert row["status"] == "done"
    else:
        assert row["status"] == "failed"
        assert row["summary"]["overall_status"] == "error"
        assert "套件为空" in row["error"]
