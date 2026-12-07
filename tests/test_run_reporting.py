"""Engine and public-reporting regressions for core runs and incomplete outcomes."""
from __future__ import annotations

import asyncio
import json
import time
from copy import deepcopy
from typing import Any

import pytest

from aichecker.checks import Budget, REGISTRY, Check, CheckContext
from aichecker.config import Config, DEFAULTS
from aichecker.engine import runner as runner_module
from aichecker.engine.presets import DEFAULT_MAX_REQUESTS, DEFAULT_SUITE, get_presets
from aichecker.engine.reporting import public_report, public_result, public_run
from aichecker.models import (
    ChatMessage,
    CheckResult,
    CheckStatus,
    ProbeRequest,
    ProbeResponse,
    RunStatus,
    Usage,
)
from aichecker.store import Store


class FakeProbeClient:
    def __init__(self, *_args: Any, **_kwargs: Any):
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args: Any):
        return None

    async def chat(self, _request, recorder=None):
        self.calls += 1
        response = ProbeResponse(ok=True, text="ok")
        if recorder:
            recorder({"ok": True})
        return response


def stub_check(check_id: str, *, status: CheckStatus = CheckStatus.PASS,
               summary: str = "检查通过。", body=None, title: str | None = None):
    async def run(self, ctx: CheckContext):
        if body is not None:
            await body(ctx)
        return self.result(
            status, 88.0, 0.92, summary,
            {"passed": 2, "total": 2, "score": 88},
            started=time.perf_counter(), ctx=ctx,
        )

    return type(
        f"Stub_{check_id}", (Check,),
        {"check_id": check_id, "title": title or check_id.title(), "run": run},
    )


@pytest.fixture

def env(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"]["db_path"] = str(tmp_path / "engine.db")
    data["storage"]["evidence_dir"] = str(tmp_path / "evidence")
    cfg = Config(data)
    store = Store(cfg)
    target_id = store.add_target(
        name="report-test", base_url="http://127.0.0.1:1", model="test-model",
        api_key="test-key", protocol="openai_chat",
    )
    monkeypatch.setattr(runner_module, "ProbeClient", FakeProbeClient)
    return cfg, store, runner_module.Engine(cfg, store), target_id


async def _wait_terminal(store: Store, run_id: int, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = store.get_run(run_id)
        if run and run["status"] in {"done", "partial", "failed", "canceled"}:
            return run
        await asyncio.sleep(0.005)
    raise TimeoutError(f"run {run_id} did not reach a terminal state")


def test_partial_run_marks_inapplicable_checks_without_discarding_completed_results():
    cfg = Config(deepcopy(DEFAULTS))
    results = [
        CheckResult(check_id="iq", title="IQ", status=CheckStatus.PASS,
                    score=84, summary="完成。"),
        CheckResult(check_id="deepseek_official", title="DeepSeek", status=CheckStatus.SKIPPED,
                    summary="仅适用于 DeepSeek 模型。"),
    ]
    summary = runner_module._aggregate(
        1, results, cfg, suite=["iq", "deepseek_official"],
        run_status=RunStatus.PARTIAL, requests_used=1, tokens_used=10,
    )
    report = public_run({
        "id": 1, "target_id": 1, "status": "partial",
        "suite": ["iq", "deepseek_official"],
        "summary": summary.model_dump(mode="json"),
    })
    assert summary.overall_status == CheckStatus.WARN
    assert summary.coverage["completed"] == 1
    assert summary.coverage["skipped"] == 1
    assert report["summary"]["overall_status"] == "warn"
    assert report["summary"]["coverage"]["skipped"] == 1
    assert "部分检查" in report["summary"]["conclusion"]


@pytest.mark.asyncio
async def test_default_run_is_core_suite_with_80_request_budget(env, monkeypatch):
    cfg, store, engine, target_id = env
    cfg.data["engine"]["max_requests_per_run"] = 400  # old config default is ignored
    observed_budgets = []
    for check_id in DEFAULT_SUITE:
        async def observe(ctx, seen=observed_budgets):
            seen.append(ctx.budget.max_requests)
        monkeypatch.setitem(REGISTRY, check_id,
                            stub_check(check_id, body=observe))

    assert DEFAULT_SUITE == (
        "fingerprint", "injection", "token_audit", "cache", "iq",
    )
    assert DEFAULT_MAX_REQUESTS == 80
    assert engine_module_default_suite() == list(DEFAULT_SUITE)
    assert get_presets()[0]["options"]["max_requests"] == 80
    run_id = await engine.run_and_wait(target_id, poll_s=0.005)
    run = store.get_run(run_id)
    assert run["status"] == "done"
    assert run["suite"] == list(DEFAULT_SUITE)
    assert observed_budgets == [80] * len(DEFAULT_SUITE)
    assert run["summary"]["coverage"] == {
        "requested": 5, "completed": 5, "errors": 0, "skipped": 0, "missing": 0,
    }


def engine_module_default_suite():
    from aichecker.checks import default_suite
    return default_suite()


@pytest.mark.asyncio
async def test_explicit_extension_suite_runs_without_becoming_default(env, monkeypatch):
    _, store, engine, target_id = env
    monkeypatch.setitem(REGISTRY, "dilution", stub_check("dilution"))
    assert "dilution" not in engine_module_default_suite()
    run_id = await engine.run_and_wait(target_id, ["dilution"], poll_s=0.005)
    run = store.get_run(run_id)
    assert run["suite"] == ["dilution"]
    assert run["status"] == "done"
    assert [r["check_id"] for r in store.list_results(run_id)] == ["dilution"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", [[], ["not-a-check"]])
async def test_empty_and_unknown_suites_are_incomplete(env, suite):
    _, store, engine, target_id = env
    run_id = await engine.run_and_wait(target_id, suite, poll_s=0.005)
    run = store.get_run(run_id)
    assert run["status"] == "failed"
    assert run["summary"]["overall_status"] == "error"
    assert "未完成" in run["summary"]["conclusion"]
    assert run["summary"].get("overall_score") is None
    if suite:
        assert store.list_results(run_id)[0]["status"] == "error"
    else:
        assert run["summary"]["coverage"]["requested"] == 0


@pytest.mark.asyncio
async def test_dead_upstream_aborts_run_early_instead_of_reporting_no_evidence(env, monkeypatch):
    """HTTP 503 for every probe: recover canaries fail, stop early, say why."""
    cfg, store, engine, target_id = env
    observed = {"calls": 0}

    class OutageClient:
        def __init__(self, *_args: Any, **_kwargs: Any):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: Any):
            return None

        async def chat(self, _request, recorder=None):
            observed["calls"] += 1
            return ProbeResponse(ok=False, http_status=503,
                                 error="Service temporarily unavailable",
                                 error_kind="http_error")

    monkeypatch.setattr(runner_module, "ProbeClient", OutageClient)
    cfg.data["engine"]["retries"] = 0
    cfg.data["engine"]["abort_after_upstream_failures"] = 3
    # Recovery is still attempted (bounded); drop the real backoff waits.
    cfg.data["engine"]["upstream_recovery_wait_s"] = 0

    run_id = await engine.run_and_wait(target_id, ["fingerprint", "injection", "iq"],
                                       poll_s=0.005)
    run = store.get_run(run_id)
    assert run["status"] == "failed"
    assert "上游连续" in (run["error"] or "")
    results = {row["check_id"]: row["status"] for row in store.list_results(run_id)}
    # Every requested check is accounted for; the untouched ones are not-run.
    assert set(results) == {"fingerprint", "injection", "iq"}
    assert all(status == "error" for status in results.values())
    summary = run["summary"]
    assert summary["upstream_health"]["aborted"] is True
    assert summary["upstream_health"]["failed"] > 0
    assert summary["coverage"]["errors"] == 3
    # The watchdog stops after one bounded canary round instead of retrying the
    # whole suite against a dead relay: 3 failed probes + 2 recovery canaries.
    assert observed["calls"] <= 6


@pytest.mark.asyncio
async def test_transient_gateway_blip_recovers_and_the_run_finishes(env, monkeypatch):
    """A short 502 burst must not leave later checks un-run ("未测")."""
    cfg, store, engine, target_id = env
    observed = {"calls": 0}

    class BlipClient:
        """The first two probes 502; everything after (canary included) works."""

        def __init__(self, *_args: Any, **_kwargs: Any):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: Any):
            return None

        async def chat(self, request, recorder=None):
            observed["calls"] += 1
            if request.purpose == "health:recovery":
                return ProbeResponse(ok=True, text="pong")
            if observed["calls"] <= 2:
                return ProbeResponse(ok=False, http_status=502,
                                     error="bad gateway", error_kind="http_error")
            return ProbeResponse(ok=True, text="ok")

    monkeypatch.setattr(runner_module, "ProbeClient", BlipClient)

    async def probe_burst(ctx):
        outcomes = []
        for _ in range(3):
            outcomes.append(await ctx.chat(ProbeRequest(
                model="", messages=[ChatMessage(role="user", content="hi")],
                max_tokens=4, purpose="blip-probe")))
        # The blip is over by the time the third probe runs: the trip was
        # recovered inside the check instead of aborting the run.
        assert outcomes[-1].ok, outcomes[-1].error
        return outcomes

    monkeypatch.setitem(REGISTRY, "fingerprint", stub_check("fingerprint", body=probe_burst))
    monkeypatch.setitem(REGISTRY, "injection", stub_check("injection", body=probe_burst))
    cfg.data["engine"]["retries"] = 0
    cfg.data["engine"]["abort_after_upstream_failures"] = 2
    cfg.data["engine"]["upstream_recovery_wait_s"] = 0

    run_id = await engine.run_and_wait(target_id, ["fingerprint", "injection"],
                                       poll_s=0.005)
    run = store.get_run(run_id)
    assert run["status"] == "done", (run["error"], run["summary"]["coverage"])
    assert run["error"] is None
    summary = run["summary"]
    assert summary["upstream_health"]["recovered"] == 1
    assert summary["upstream_health"]["aborted"] is False
    # Neither check was stubbed out as "未执行".
    statuses = {row["check_id"]: row["status"] for row in store.list_results(run_id)}
    assert statuses == {"fingerprint": "pass", "injection": "pass"}
    assert "未执行" not in json.dumps(summary, ensure_ascii=False)


@pytest.mark.asyncio
async def test_check_without_a_data_source_is_cancelled_not_left_as_untested(env, monkeypatch):
    """A check that cancels itself for lack of evidence leaves no 未测 card."""
    _, store, engine, target_id = env
    monkeypatch.setitem(REGISTRY, "fingerprint", stub_check("fingerprint"))

    async def cancel_itself(self, ctx):
        return self.result(
            CheckStatus.SKIPPED, None, 0.0,
            "数据源不可用，此检测已取消。",
            {"cancelled": True}, [], time.perf_counter(), ctx,
            error="not_applicable")

    monkeypatch.setitem(REGISTRY, "source_check", type(
        "Stub_cancelled_source_check", (Check,),
        {"check_id": "source_check", "title": "无数据源检测",
         "run": cancel_itself}))

    run_id = await engine.run_and_wait(target_id, ["fingerprint", "source_check"],
                                       poll_s=0.005)
    run = store.get_run(run_id)
    summary = run["summary"]

    assert run["status"] == "done"
    assert run["error"] is None
    # The cancelled check is not requested coverage any more and has no row.
    assert summary["coverage"] == {"requested": 1, "completed": 1,
                                   "errors": 0, "skipped": 0, "missing": 0}
    assert [row["check_id"] for row in store.list_results(run_id)] == ["fingerprint"]
    assert [item["check_id"] for item in summary["cancelled_checks"]] == ["source_check"]
    assert "已取消" in summary["conclusion"]
    assert "未执行" not in json.dumps(summary, ensure_ascii=False)


def test_public_run_omits_cancelled_checks_and_notes_them():
    """A cancelled check must not make the projected run look incomplete."""
    report = public_run({
        "id": 9, "target_id": 1, "status": "done",
        "suite": ["fingerprint", "source_check"],
        "summary": {
            "run_id": 9, "target_id": 1, "status": "done",
            "overall_status": "pass", "conclusion": "检测已完成。",
            "coverage": {"requested": 1, "completed": 1, "errors": 0,
                         "skipped": 0, "missing": 0},
            "checks": [{"check_id": "fingerprint", "title": "模型行为指纹",
                        "status": "pass", "summary": "指纹通过。",
                        "metrics": {"passed": 7, "total": 7},
                        "confidence": 0.9}],
            "cancelled_checks": [{
                "check_id": "source_check", "title": "无数据源检测",
                "reason": "已取消账单对账：面板无用量日志，没有可对账的数据。",
            }],
        },
    })
    summary = report["summary"]

    assert summary["coverage"]["requested"] == 1
    assert summary["coverage"]["missing"] == 0
    assert summary["overall_status"] == "pass"
    assert [item["check_id"] for item in summary["cancelled_checks"]] == ["source_check"]
    assert "已取消" in summary["conclusion"]
    assert "运行未完成" not in summary["conclusion"]


@pytest.mark.asyncio
async def test_schedule_ownership_sentinel_is_not_reported_as_unknown_check(env, monkeypatch):
    """panel_sync tags its schedule suite; the engine must drop the marker."""
    _, store, engine, target_id = env
    monkeypatch.setitem(REGISTRY, "injection", stub_check("injection"))
    run_id = await engine.run_and_wait(
        target_id, ["panel_sync", "injection"], poll_s=0.005)
    run = store.get_run(run_id)

    assert run["suite"] == ["injection"]
    assert run["status"] == "done"
    assert run["error"] is None
    assert [row["check_id"] for row in store.list_results(run_id)] == ["injection"]
    assert run["summary"]["coverage"] == {
        "requested": 1, "completed": 1, "errors": 0, "skipped": 0, "missing": 0,
    }


@pytest.mark.asyncio
async def test_disabled_check_is_reported_as_skipped_not_pass(env, monkeypatch):
    cfg, store, engine, target_id = env
    monkeypatch.setitem(REGISTRY, "source_check", stub_check("source_check"))
    cfg.data["checks"]["source_check"] = {"enabled": False}
    run_id = await engine.run_and_wait(target_id, ["source_check"], poll_s=0.005)
    result = store.list_results(run_id)[0]
    summary = store.get_run(run_id)["summary"]
    assert result["status"] == "skipped"
    assert store.get_run(run_id)["status"] == "failed"
    assert summary["overall_status"] == "error"
    assert summary["coverage"]["skipped"] == 1


@pytest.mark.asyncio
async def test_budget_exhaustion_cannot_be_swallowed_into_pass(env, monkeypatch):
    _, store, engine, target_id = env

    async def spend_budget(ctx):
        response = await ctx.chat(ProbeRequest(
            model="", messages=[ChatMessage(role="user", content="test")]), est_tokens=1)
        assert response.error_kind == "budget"

    monkeypatch.setitem(REGISTRY, "source_check", stub_check(
        "source_check", summary="检查通过。", body=spend_budget))
    run_id = await engine.run_and_wait(
        target_id, ["source_check"], {"max_requests": 0}, poll_s=0.005)
    run = store.get_run(run_id)
    result = store.list_results(run_id)[0]
    assert run["status"] == "failed"
    assert result["status"] == "error"
    assert result["summary"] == "请求预算已耗尽，本项检测未完成。"
    assert run["summary"]["overall_status"] == "error"
    assert "预算" in run["summary"]["error"]


@pytest.mark.asyncio
async def test_all_check_errors_are_counted_and_never_aggregate_pass(env, monkeypatch):
    _, store, engine, target_id = env

    async def explode(_ctx):
        raise OSError("upstream unavailable")

    for check_id in ("bad_a", "bad_b"):
        monkeypatch.setitem(REGISTRY, check_id,
                            stub_check(check_id, body=explode))
    run_id = await engine.run_and_wait(target_id, ["bad_a", "bad_b"], poll_s=0.005)
    run = store.get_run(run_id)
    results = store.list_results(run_id)
    assert run["status"] == "failed"
    assert run["summary"]["overall_status"] == "error"
    assert run["summary"]["coverage"]["errors"] == 2
    assert [result["status"] for result in results] == ["error", "error"]


@pytest.mark.asyncio
async def test_failed_upstream_call_consumes_exactly_one_request(env, monkeypatch):
    _, store, engine, target_id = env

    class BrokenProbeClient(FakeProbeClient):
        async def chat(self, _request, recorder=None):
            raise OSError("offline")

    monkeypatch.setattr(runner_module, "ProbeClient", BrokenProbeClient)

    async def issue_request(ctx):
        await ctx.chat(ProbeRequest(
            model="", messages=[ChatMessage(role="user", content="test")]))

    monkeypatch.setitem(REGISTRY, "broken", stub_check("broken", body=issue_request))
    run_id = await engine.run_and_wait(target_id, ["broken"], poll_s=0.005)
    row = store.get_run(run_id)
    result = store.list_results(run_id)[0]
    assert row["requests_used"] == 1
    assert row["summary"]["requests_used"] == 1
    assert result["requests_used"] == 1
    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_cancel_keeps_partial_results_and_reports_incomplete(env, monkeypatch):
    _, store, engine, target_id = env
    entered = asyncio.Event()

    async def block(_ctx):
        entered.set()
        await asyncio.Future()

    monkeypatch.setitem(REGISTRY, "first", stub_check("first"))
    monkeypatch.setitem(REGISTRY, "slow", stub_check("slow", body=block))
    run_id = engine.start_run(target_id, ["first", "slow"])
    assert engine.get_progress(run_id)["status"] == "queued"
    assert store.get_run(run_id)["progress"] == 0
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert engine.cancel(run_id) is True
    run = await _wait_terminal(store, run_id)
    results = store.list_results(run_id)
    assert run["status"] == "canceled"
    assert [result["status"] for result in results] == ["pass", "error"]
    assert run["summary"]["status"] == "canceled"
    assert run["summary"]["overall_status"] == "error"
    assert "取消" in run["summary"]["conclusion"]
    assert run["summary"]["coverage"]["completed"] == 1


@pytest.mark.asyncio
async def test_duplicate_active_target_rejected_and_queued_cancel_persisted(env):
    _, store, engine, target_id = env
    run_id = engine.start_run(target_id, [])
    with pytest.raises(ValueError, match="already has active run"):
        engine.start_run(target_id, [])
    assert engine.cancel(run_id) is True
    row = store.get_run(run_id)
    assert row["status"] == "canceled"
    assert row["summary"]["overall_status"] == "error"


@pytest.mark.asyncio
async def test_run_and_wait_timeout_cancels_underlying_run(env, monkeypatch):
    _, store, engine, target_id = env
    entered = asyncio.Event()

    async def block(_ctx):
        entered.set()
        await asyncio.Future()

    monkeypatch.setitem(REGISTRY, "slow", stub_check("slow", body=block))
    with pytest.raises(TimeoutError, match="cancellation requested"):
        await engine.run_and_wait(target_id, ["slow"], timeout_s=0.05, poll_s=0.005)
    run = store.list_runs(target_id=target_id)[0]
    assert run["status"] == "canceled"
    assert entered.is_set()


@pytest.mark.parametrize("value", [True, -1, 1.5, "not-a-number"])
def test_invalid_budget_overrides_fail_before_run_is_created(env, value):
    _, store, engine, target_id = env
    with pytest.raises(ValueError, match="max_requests"):
        engine.start_run(target_id, [], {"max_requests": value})
    assert store.list_runs(target_id=target_id) == []


def test_recovery_is_explicit_and_preserves_partial_results_and_findings(env):
    cfg, store, _, target_id = env
    run_id = store.create_run(target_id, ["first", "second"], {})
    store.update_run(run_id, status="running", progress=0.5,
                     started_at=time.time() - 3)
    store.add_result(run_id, "first", "First", "pass", 95, 0.9,
                     "检查通过。", {"passed": 3, "total": 3}, 25, 1, 40)
    store.add_finding(run_id, target_id, None, "first", "low", "fact",
                      "保留的发现", "已有检查事实", {"expected": "a"})

    engine = runner_module.Engine(cfg, store)
    assert store.get_run(run_id)["status"] == "running"
    assert engine.recover_interrupted_runs() == 1
    recovered = store.get_run(run_id)
    assert recovered["status"] == "failed"
    assert recovered["summary"]["overall_status"] == "error"
    assert recovered["summary"]["coverage"] == {
        "requested": 2, "completed": 1, "errors": 0, "skipped": 0, "missing": 1,
    }
    assert recovered["summary"]["checks"][0]["findings"][0]["title"] == "保留的发现"
    assert recovered["summary"]["requests_used"] == 1
    assert "服务重启" in recovered["summary"]["error"]


def test_cancel_untracked_interrupted_run_persists_canceled_summary(env):
    _, store, engine, target_id = env
    run_id = store.create_run(target_id, ["first"], {})
    store.update_run(run_id, status="running", progress=0.2)
    assert engine.cancel(run_id) is True
    run = store.get_run(run_id)
    assert run["status"] == "canceled"
    assert run["summary"]["overall_status"] == "error"
    assert "遗留运行已取消" in run["error"]


@pytest.mark.asyncio
async def test_shutdown_cancels_active_local_run_and_writes_partial_report(env, monkeypatch):
    _, store, engine, target_id = env
    entered = asyncio.Event()

    async def block(_ctx):
        entered.set()
        await asyncio.Future()

    monkeypatch.setitem(REGISTRY, "slow", stub_check("slow", body=block))
    run_id = engine.start_run(target_id, ["slow"])
    await asyncio.wait_for(entered.wait(), timeout=1)
    await engine.shutdown()
    row = store.get_run(run_id)
    assert row["status"] == "canceled"
    assert row["summary"]["overall_status"] == "error"
    assert row["summary"]["checks"][-1]["status"] == "error"


@pytest.mark.asyncio
async def test_shutdown_stops_background_worker_loop(env, monkeypatch):
    _, store, engine, target_id = env
    entered = __import__("threading").Event()

    async def block(_ctx):
        entered.set()
        await asyncio.sleep(3600)

    monkeypatch.setitem(REGISTRY, "slow", stub_check("slow", body=block))
    run_id = await asyncio.to_thread(engine.start_run, target_id, ["slow"])
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), timeout=2)
    thread = engine._bg_thread
    await engine.shutdown()
    assert store.get_run(run_id)["status"] == "canceled"
    assert thread is not None and not thread.is_alive()
    assert engine._bg_loop is None


@pytest.mark.asyncio
async def test_concurrent_estimates_are_reserved_before_requests(env):
    cfg, store, _, target_id = env
    gate = asyncio.Event()
    started = asyncio.Event()

    class GatedClient:
        calls = 0

        async def chat(self, _request, recorder=None):
            self.calls += 1
            started.set()
            await gate.wait()
            return ProbeResponse(ok=True, usage=Usage(total_tokens=40))

    client = GatedClient()
    ctx = CheckContext(
        spec=runner_module._spec_from_row(store.get_target(target_id)),
        client=client, cfg=cfg, store=store,
        budget=Budget(max_requests=2, max_tokens=180),
    )
    request = ProbeRequest(model="test-model", messages=[
        ChatMessage(role="user", content="parallel")])
    first = asyncio.create_task(ctx.chat(request, est_tokens=120))
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(ctx.chat(request, est_tokens=120))
    await asyncio.sleep(0)
    refused = await second
    assert refused.error_kind == "budget"
    assert client.calls == 1
    assert ctx.budget.reserved_tokens == 120
    gate.set()
    response = await first
    assert response.ok is True
    assert ctx.budget.used_tokens == 40
    assert ctx.budget.reserved_tokens == 0
    assert ctx.budget.exhausted is True


@pytest.mark.asyncio
async def test_actual_usage_above_budget_marks_run_incomplete(env, monkeypatch):
    _, store, engine, target_id = env

    class OveruseProbeClient(FakeProbeClient):
        async def chat(self, _request, recorder=None):
            return ProbeResponse(ok=True, usage=Usage(total_tokens=200))

    monkeypatch.setattr(runner_module, "ProbeClient", OveruseProbeClient)

    async def call(ctx):
        await ctx.chat(ProbeRequest(model="test-model", messages=[
            ChatMessage(role="user", content="estimated 120")]), est_tokens=120)

    monkeypatch.setitem(REGISTRY, "overuse", stub_check("overuse", body=call))
    run_id = await engine.run_and_wait(
        target_id, ["overuse"], {"max_tokens": 180}, poll_s=0.005)
    row = store.get_run(run_id)
    result = store.list_results(run_id)[0]
    assert result["tokens_used"] == 200
    assert row["tokens_used"] == 200
    assert result["status"] == "error"
    assert row["summary"]["overall_status"] == "error"
    assert "预算" in row["summary"]["error"]


def test_public_projection_removes_scores_but_keeps_counts_and_evidence():
    raw_result = {
        "check_id": "iq", "title": "能力检测", "status": "warn",
        "score": 55, "confidence": 0.8, "summary": "总分 55，准确率 50%",
        "metrics": {"score": 55, "passed": 2, "total": 4, "accuracy": 0.5},
        "findings": [{"title": "算术题", "evidence": {
            "expected": {"score": "3/4"}, "actual": {"score": "2/4"},
        }}],
    }
    report = public_result(raw_result)
    assert "score" not in report and "confidence" not in report
    assert "总分" not in report["summary"] and "准确率" not in report["summary"]
    assert report["metrics"] == {"passed": 2, "total": 4}
    assert report["findings"][0]["evidence"]["expected"]["score"] == "3/4"
    assert report["findings"][0]["evidence"]["actual"]["score"] == "2/4"


def test_public_report_recursively_redacts_secrets_and_preserves_placeholders():
    projected = public_report({
        "headers": {"Authorization": "Bearer live-secret", "Cookie": "sid=private",
                     "X-Api-Key": "header-api-secret"},
        "extra": {"nested": {"admin_key": "admin-secret", "access_token": "token-secret"}},
        "config": {"api_key": "<set>", "score": 71, "weight": 1.4},
        "evidence": {"expected_score": "3/4", "actual_score": "2/4"},
    })
    text = json.dumps(projected)
    for secret in ("live-secret", "sid=private", "header-api-secret",
                   "admin-secret", "token-secret"):
        assert secret not in text
    assert projected["config"]["api_key"] == "<set>"
    assert "score" not in projected["config"] and "weight" not in projected["config"]
    assert projected["evidence"] == {"expected_score": "3/4", "actual_score": "2/4"}


def test_public_run_projects_legacy_scored_history_as_direct_conclusion():
    legacy = {
        "id": 9, "target_id": 3, "status": "done", "suite": '["iq"]',
        "overall_score": 67, "risk_grade": "C", "config": {"weight": 1.2},
        "summary": {
            "run_id": 9, "target_id": 3, "status": "done",
            "overall_status": "warn", "overall_score": 67, "risk_grade": "C",
            "checks": [{"check_id": "iq", "title": "能力检测", "score": 67,
                        "summary": "得分 67/100", "metrics": {"passed": 2, "total": 3}}],
        },
    }
    report = public_run(legacy)
    serialized = json.dumps(report, ensure_ascii=False)
    for field in ('"score"', 'overall_score', 'risk_grade', '"weight"', '得分 67'):
        assert field not in serialized
    assert report["summary"]["overall_status"] == "warn"
    assert report["summary"]["conclusion"]
    assert report["summary"]["checks"][0]["metrics"] == {"passed": 2, "total": 3}
