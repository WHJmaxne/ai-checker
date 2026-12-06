"""Absent billing sources must not return as cards in historical reports."""
from __future__ import annotations

from copy import deepcopy
import importlib
import json
import time

from fastapi.testclient import TestClient
import pytest

from aichecker.checks.base import Budget, Check, CheckContext, REGISTRY
from aichecker.checks.billing import BillingCheck
from aichecker.config import Config, DEFAULTS
from aichecker.engine.reporting import public_run
from aichecker.engine.runner import Engine
from aichecker.models import CheckStatus, TargetSpec
from aichecker.store import Store


MANUAL_REASON = ("未关联面板实例（手动目标），跳过账单对账；如在同一台机器部署面板，"
                 "请通过自动发现创建目标以启用此项。")


def history(billing, *, status="partial", error=None, cancelled=None):
    return {
        "id": 154, "target_id": 1, "status": status, "error": error,
        "suite": ["fingerprint", "billing"],
        "summary": {
            "status": status, "overall_status": "warn",
            "conclusion": "部分检查因目标模型不适用而跳过。",
            "checks": [{"check_id": "fingerprint", "status": "pass",
                        "summary": "行为探针已完成。", "metrics": {}}, billing],
            "cancelled_checks": cancelled or [],
        },
    }


@pytest.mark.parametrize("billing", [
    {"check_id": "billing", "status": "skipped", "summary": MANUAL_REASON, "metrics": {}},
    {"check_id": "billing", "status": "inconclusive", "metrics": {"panel_logs": {"total": 0}}},
    {"check_id": "billing", "status": "pass", "metrics": {"panel_logs": {"total": 0}}},
    {"check_id": "billing", "status": "skipped", "error": "not_applicable",
     "summary": "已取消账单对账。", "metrics": {"cancelled": True}},
])
def test_old_no_source_billing_is_cancelled_without_rewriting_history(billing):
    raw = history(billing)
    before = deepcopy(raw)
    report = public_run(raw)
    summary = report["summary"]
    assert raw == before
    assert report["status"] == "done"
    assert summary["overall_status"] == "pass"
    assert summary["coverage"] == {
        "known": True, "requested": 1, "completed": 1, "errors": 0, "skipped": 0, "missing": 0,
    }
    assert [row["check_id"] for row in summary["checks"]] == ["fingerprint"]
    assert [row["check_id"] for row in summary["cards"]] == ["fingerprint"]
    assert [row["check_id"] for row in summary["cancelled_checks"]] == ["billing"]
    assert "部分检查" not in summary["conclusion"]
    assert "已取消" in summary["conclusion"]
    again = public_run(report)
    assert again["summary"]["conclusion"].count("已取消不适用的检测项") == 1


@pytest.mark.parametrize("billing", [
    {"check_id": "billing", "status": "error", "error": "upstream_unavailable", "metrics": {}},
    {"check_id": "billing", "status": "skipped", "metrics": {"_error": "disabled"}},
    {"check_id": "billing", "status": "inconclusive", "summary": "无法读取面板日志：TimeoutError", "metrics": {}},
    {"check_id": "billing", "status": "inconclusive", "summary": "缺少价格表", "metrics": {"panel_logs": {"total": 3}}},
    {"check_id": "billing", "status": "fail", "metrics": {"panel_logs": {"total": 0}}},
    {"check_id": "billing", "status": "pass", "metrics": {"panel_logs": {"total": 0}, "reconciliation": {"matched_log_count": 1, "charged_quota_matched": 5}}},
])
def test_real_billing_evidence_and_execution_errors_remain_visible(billing):
    report = public_run(history(billing))
    assert "billing" in [row["check_id"] for row in report["summary"]["cards"]]
    assert not report["summary"]["cancelled_checks"]


def test_hiding_old_billing_does_not_make_failed_or_cancelled_run_successful():
    billing = {"check_id": "billing", "status": "skipped", "summary": MANUAL_REASON}
    for status in ("failed", "canceled"):
        report = public_run(history(billing, status=status, error="run interrupted"))
        assert report["status"] == status
        assert report["summary"]["overall_status"] == "error"
        assert "billing" not in [row["check_id"] for row in report["summary"]["cards"]]


def test_new_manual_target_cancels_billing_without_contacting_upstream():
    import asyncio
    context = CheckContext(TargetSpec(model="test-model"), None, Config({}),
                           store=None, budget=Budget(1, 1))
    result = asyncio.run(BillingCheck().run(context))
    assert result.status == CheckStatus.SKIPPED
    assert result.error == "not_applicable"
    assert result.metrics["cancelled"] is True
    assert context.used_requests == 0


@pytest.mark.asyncio
async def test_engine_drops_real_manual_billing_branch_from_new_run(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "engine.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data)
    store = Store(cfg)
    target_id = store.add_target(name="manual", base_url="http://127.0.0.1:1", model="test")

    class LocalCheck(Check):
        check_id = "fingerprint"
        title = "local"

        async def run(self, ctx):
            return self.result(CheckStatus.PASS, None, 1, "完成。", {}, [], time.perf_counter(), ctx)

    monkeypatch.setitem(REGISTRY, "fingerprint", LocalCheck)
    engine = Engine(cfg, store)
    run_id = await engine.run_and_wait(target_id, ["fingerprint", "billing"], poll_s=0.005)
    row = store.get_run(run_id)
    assert row["status"] == "done"
    assert [r["check_id"] for r in store.list_results(run_id)] == ["fingerprint"]
    assert row["summary"]["coverage"]["requested"] == 1
    assert row["summary"]["cancelled_checks"][0]["check_id"] == "billing"


def test_history_list_detail_and_export_share_filtered_results(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "api.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data)
    store = Store(cfg)
    module = importlib.import_module("aichecker.web.app")
    monkeypatch.setattr(module, "store", store)
    monkeypatch.setattr(module, "cfg", cfg)
    client = TestClient(module.app)
    target_id = store.add_target(name="manual", base_url="http://127.0.0.1:1", model="test")
    run_id = store.create_run(target_id, ["fingerprint", "billing"], {})
    store.add_result(run_id, "fingerprint", "指纹", "pass", None, .5, "完成。", {}, 0)
    store.add_result(run_id, "billing", "隐藏计费", "skipped", None, 0, MANUAL_REASON, {}, 0)
    store.update_run(run_id, status="partial", summary={"overall_status": "warn", "checks": store.list_results(run_id)})
    before = (store.get_run(run_id), store.list_results(run_id))

    listing = client.get("/api/runs?page=1&page_size=20").json()["runs"][0]
    for path in (f"/api/runs/{run_id}", f"/api/runs/{run_id}?include_records=false", f"/api/runs/{run_id}/export"):
        response = client.get(path)
        assert response.status_code == 200
        result = json.loads(response.text)
        assert result["run"]["status"] == "done"
        assert result["run"]["summary"] == listing["summary"]
        assert [r["check_id"] for r in result["results"]] == ["fingerprint"]
        assert [r["check_id"] for r in result["run"]["summary"]["cards"]] == ["fingerprint"]
    assert (store.get_run(run_id), store.list_results(run_id)) == before
