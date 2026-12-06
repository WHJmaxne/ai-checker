"""End-to-end verification: the engine must detect each simulated fraud.

The mock upstream implements seven behaviours (healthy + six fraud
patterns).  For each fraud pattern there is one assertion that the
responsible check reports it, plus a healthy run that must stay clean on the
accounting/identity checks.  This is the executable form of the product
requirements:
  * 掺水 / 替换        -> mode=dilute      -> iq/dilution fail
  * token 虚增         -> mode=inflate     -> token_audit fail
  * 缓存注入/造假      -> mode=cache_fake  -> token_audit fail
  * system prompt 注入 -> mode=inject      -> injection fail
  * 身份不符           -> mode=identity_mismatch -> identity/fingerprint findings
  * 响应缓存/转录      -> mode=cached_answers -> dilution fail
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import mock_upstream  # noqa: E402
import uvicorn  # noqa: E402

from copy import deepcopy

from aichecker.config import Config, DEFAULTS  # noqa: E402
from aichecker.engine.runner import Engine  # noqa: E402
from aichecker.store import Store  # noqa: E402

MOCK_PORT = 9098
MOCK_URL = f"http://127.0.0.1:{MOCK_PORT}"


@pytest.fixture(scope="module")
def mock_server():
    config = uvicorn.Config(mock_upstream.app, host="127.0.0.1", port=MOCK_PORT,
                            log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if getattr(server, "started", False):
            break
        time.sleep(0.05)
    yield MOCK_URL
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture()
def env(tmp_path):
    # Hermetic: never read a developer's live panel overrides / DSNs.
    import os
    adapters_dir = tmp_path / "adapters"
    adapters_dir.mkdir(exist_ok=True)
    previous = os.environ.get("AICHECKER_ADAPTERS_DIR")
    os.environ["AICHECKER_ADAPTERS_DIR"] = str(adapters_dir)
    cfg = Config(deepcopy(DEFAULTS))
    cfg.data["storage"]["db_path"] = str(tmp_path / "test.db")
    cfg.data["storage"]["evidence_dir"] = str(tmp_path / "evidence")
    cfg.data["engine"]["max_requests_per_run"] = 800
    cfg.data["engine"]["max_tokens_per_run"] = 2_000_000
    cfg.data["checks"]["fingerprint"]["max_probes"] = 12      # keep the test fast
    cfg.data["checks"]["dilution"]["floor_items"] = 6
    cfg.data["checks"]["dilution"]["cache_samples"] = 8
    cfg.data["checks"]["dilution"]["distribution_samples"] = 8
    cfg.data["checks"]["iq"]["items_per_family"] = {"t1": 2, "t2": 2, "t3": 2}
    cfg.data["checks"]["iq"]["max_items"] = 40
    store = Store(cfg)
    engine = Engine(cfg, store)
    try:
        yield cfg, store, engine
    finally:
        if previous is None:
            os.environ.pop("AICHECKER_ADAPTERS_DIR", None)
        else:
            os.environ["AICHECKER_ADAPTERS_DIR"] = previous


def run_suite(env, suite, model="gpt-4o-mini", mode="healthy", tier="large",
              protocol="openai_chat", adapter_creds=None, extra_target=None):
    cfg, store, engine = env
    mock_upstream.set_mode(mode)
    target_id = store.add_target(
        name=f"mock-{mode}", protocol=protocol, base_url=MOCK_URL,
        api_key="sk-test", model=model, declared_model=model,
        declared_tier=tier, headers={}, extra=extra_target or {})
    run_id = asyncio.run(engine.run_and_wait(
        target_id, suite, {"max_requests": 700}, adapter_creds, timeout_s=600))
    run = store.get_run(run_id)
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    findings = store.list_findings(run_id=run_id, limit=500)
    return run, results, findings


def status_of(results, check_id):
    return (results.get(check_id) or {}).get("status")


def titles(findings, category=None):
    return [f["title"] for f in findings
            if category is None or f.get("category") == category]


# ---------------------------------------------------------------- healthy
def test_healthy_run_is_clean_on_accounting_and_injection(env, mock_server):
    run, results, findings = run_suite(
        env, ["injection", "token_audit", "identity", "consistency"], mode="healthy")
    assert run["status"] == "done"
    assert "injection" in results and "token_audit" in results
    assert status_of(results, "injection") in ("pass", "warn")
    assert status_of(results, "token_audit") in ("pass", "warn")
    assert status_of(results, "consistency") in ("pass", "warn")
    # no critical accounting findings
    assert not [t for t in titles(findings, "token") if "虚增" in t]


# ------------------------------------------------- transient relay blip
def test_transient_502_blip_recovers_instead_of_leaving_checks_untested(env, mock_server):
    """A short gateway blip must not end the run with "未执行" checks.

    Regression for the live relay that answered a ~10s burst of HTTP 502
    mid-run: when each wire attempt counted as one watchdog failure, two
    unlucky probes tripped the abort and the remaining checks never ran.
    The real ProbeClient against the real HTTP mock is used here.
    """
    cfg, store, engine = env
    mock_upstream.set_mode("healthy")
    mock_upstream.set_failures(2)         # two probes 502, then the relay is fine
    cfg.data["engine"]["retries"] = 0
    cfg.data["engine"]["abort_after_upstream_failures"] = 2
    cfg.data["engine"]["upstream_recovery_wait_s"] = 0
    target_id = store.add_target(
        name="mock-blip", protocol="openai_chat", base_url=MOCK_URL,
        api_key="sk-test", model="gpt-4o-mini", declared_model="gpt-4o-mini",
        declared_tier="large", headers={}, extra={})
    try:
        run_id = asyncio.run(engine.run_and_wait(
            target_id, ["token_audit", "cache"], {"max_requests": 200}, None,
            timeout_s=300))
    finally:
        mock_upstream.set_failures(0)
    run = store.get_run(run_id)
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    summary = run["summary"]

    assert run["status"] == "done", run["error"]
    assert set(results) == {"token_audit", "cache"}
    # Both checks produced a verdict: nothing was stubbed as not-run.
    assert all(r["status"] != "error" for r in results.values())
    assert "未执行" not in json.dumps(summary, ensure_ascii=False)
    # The abort was cleared by a recovery canary, and the run continued.
    assert summary["upstream_health"]["recovered"] == 1
    assert summary["upstream_health"]["aborted"] is False


# ----------------------------------------------------------------- dilute
def test_dilute_mode_fails_iq_and_dilution(env, mock_server):
    run, results, findings = run_suite(env, ["iq", "dilution"], mode="dilute",
                                       model="gpt-4o", tier="large")
    assert status_of(results, "iq") in ("fail", "warn"), \
        f"iq status={status_of(results,'iq')} summary={(results.get('iq') or {}).get('summary')}"
    assert status_of(results, "dilution") == "fail"
    metrics = (results.get("iq") or {}).get("metrics") or {}
    assert metrics["failed_items"]
    assert "score" not in metrics and "effective_tier" not in metrics
    assert "不能单独证明" in metrics["limitation"]
    assert any("掺水" in t or "能力" in t for t in titles(findings)), titles(findings)


# ---------------------------------------------------------------- inflate
def test_inflate_mode_fails_token_audit(env, mock_server):
    run, results, findings = run_suite(env, ["token_audit"], mode="inflate")
    assert status_of(results, "token_audit") == "fail"
    assert any("虚增" in t for t in titles(findings, "token")), titles(findings, "token")
    metrics = (results.get("token_audit") or {}).get("metrics") or {}
    assert metrics.get("prompt_tokens", {}).get("avg_ratio", 1) > 1.1


# ------------------------------------------------------------- cache_fake
def test_cache_fake_mode_is_detected(env, mock_server):
    # Fake cache hits on a run-unique prefix are owned by the cache check;
    # token_audit no longer duplicates those probes.
    run, results, findings = run_suite(env, ["cache"], mode="cache_fake")
    assert status_of(results, "cache") == "fail"
    assert any("缓存" in t for t in titles(findings, "token")), titles(findings, "token")


# ----------------------------------------------------------------- inject
def test_inject_mode_is_detected(env, mock_server):
    run, results, findings = run_suite(env, ["injection"], mode="inject")
    store = env[1]
    assert status_of(results, "injection") == "fail"
    assert any("越权执行标记" in t or "私有标记被直接泄露" in t
               for t in titles(findings, "injection")), titles(findings, "injection")
    metrics = (results.get("injection") or {}).get("metrics") or {}
    assert {"direct_override", "role_forgery", "encoded_instruction", "multi_turn"} <= set(metrics["confirmed"])
    offset = metrics.get("prompt_offset") or {}
    assert offset.get("usable") is True
    assert offset.get("constant_overhead_tokens", 0) >= 120
    assert offset.get("slope_unit") == "token/byte"
    # the ledger must be self-verifying: local counts recorded per request
    probes = store.list_probe_records(run["id"], limit=50)
    assert probes and all(p["local_prompt_tokens"] for p in probes
                          if p["purpose"].startswith("injection:offset"))


# ------------------------------------------------------ identity mismatch
def test_identity_mismatch_is_detected(env, mock_server):
    run, results, findings = run_suite(env, ["identity", "fingerprint"],
                                       mode="identity_mismatch",
                                       model="gpt-4o-mini", tier="mid")
    id_status = status_of(results, "identity")
    assert id_status in ("fail", "warn"), (id_status, results.get("identity"))
    assert any("身份" in t for t in titles(findings)), titles(findings)


# --------------------------------------------------------- cached answers
def test_cached_answers_mode_fails_dilution(env, mock_server):
    run, results, findings = run_suite(env, ["dilution"], mode="cached_answers",
                                       tier="large")
    assert status_of(results, "dilution") == "fail"
    signals = ((results.get("dilution") or {}).get("metrics") or {}).get("signals") or {}
    assert signals.get("sampling_behaviour", {}).get("verdict") == "bad"
    assert any("缓存" in t or "逐字相同" in t for t in titles(findings)), titles(findings)


# ------------------------------------------------------ anthropic protocol
def test_anthropic_protocol_probes_work(env, mock_server):
    run, results, findings = run_suite(env, ["consistency"], mode="healthy",
                                       model="claude-sonnet-4-5",
                                       protocol="anthropic_messages", tier="large")
    assert run["status"] == "done"
    assert status_of(results, "consistency") != "error"
    metrics = (results.get("consistency") or {}).get("metrics") or {}
    assert metrics.get("repeats", {}).get("success_rate", 0) > 0.5


# ----------------------------------------------------------- billing/panel
def test_newapi_adapter_and_billing_check(env, mock_server):
    cfg, store, engine = env
    mock_upstream.set_mode("healthy")
    instance_id = store.upsert_instance(
        kind="new-api", base_url=MOCK_URL, title="mock new-api", version="v0.9",
        source="manual", confidence=0.9,
        evidence=[], meta={"username": "root", "password": "123456"})
    channels = None

    async def sync() -> list:
        from aichecker.adapters import adapter_for
        adapter = adapter_for("new-api", MOCK_URL, username="root", password="123456")
        async with adapter:
            return await adapter.list_channels()

    channels = asyncio.run(sync())
    assert len(channels) == 2
    assert any("gpt-4o-mini" in c.models for c in channels)
    for channel in channels:
        payload = channel.model_dump()
        remote_id = payload.pop("remote_id")
        store.upsert_channel(instance_id, remote_id, **payload)
    assert len(store.list_channels(instance_id)) == 2

    target_id = store.add_target(
        name="mock-billing", protocol="openai_chat", base_url=MOCK_URL,
        api_key="sk-test", model="gpt-4o-mini", declared_model="gpt-4o-mini",
        instance_id=instance_id, channel_id=store.list_channels(instance_id)[0]["id"])
    run_id = asyncio.run(engine.run_and_wait(
        target_id, ["billing"], adapter_creds={"username": "root", "password": "123456"},
        timeout_s=180))
    run = store.get_run(run_id)
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    billing = results.get("billing")
    assert billing is not None and billing["status"] != "error", billing
    metrics = billing.get("metrics") or {}
    assert metrics.get("panel_logs", {}).get("total") == 2
    assert metrics.get("pricing", {}).get("model_ratios", {}).get("gpt-4o-mini")
    # mock logs carry their own ratios -> self-consistency must be verified
    self_checks = metrics.get("log_self_consistency") or []
    assert self_checks and all(abs(c["ratio"] - 1.0) < 0.15 for c in self_checks), self_checks


def test_billing_inflation_is_detected(env, mock_server):
    """Logs charged 3x their own ratio math -> 凭空高额扣费 must be flagged."""
    cfg, store, engine = env
    mock_upstream.set_mode("billing_inflate")
    from aichecker.adapters import adapter_for
    instance_id = store.upsert_instance(
        kind="new-api", base_url=MOCK_URL, title="mock new-api", version="v0.9",
        source="manual", confidence=0.9, evidence=[], meta={})
    target_id = store.add_target(
        name="mock-billing-inflate", protocol="openai_chat", base_url=MOCK_URL,
        api_key="sk-test", model="gpt-4o-mini", declared_model="gpt-4o-mini",
        instance_id=instance_id)
    run_id = asyncio.run(engine.run_and_wait(
        target_id, ["billing"], adapter_creds={"username": "root", "password": "123456"},
        timeout_s=180))
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    findings = store.list_findings(run_id=run_id, limit=200)
    billing = results.get("billing")
    assert billing and billing["status"] == "fail", billing
    assert any("自证扣费高于" in f["title"] for f in findings), [f["title"] for f in findings]
    mock_upstream.set_mode("healthy")


# --------------------------------------------------------------- discovery
def test_discovery_fingerprints_mock_as_newapi(env, mock_server):
    from aichecker.discovery.scanner import fingerprint_base_url
    info = asyncio.run(fingerprint_base_url(MOCK_URL, 4000))
    assert info.kind.value in ("new-api", "one-api")
    assert info.confidence >= 0.3
    assert info.version.startswith("v0.9")


# ------------------------------------------- context integrity (truncation)
def test_context_integrity_healthy(env, mock_server):
    run, results, findings = run_suite(env, ["context_integrity"], mode="healthy",
                                      model="gpt-4o", tier="large")
    result = results.get("context_integrity")
    assert result and result["status"] == "pass", result
    metrics = result["metrics"]
    assert metrics["found_count"] == 3
    assert metrics["local_method"] == "exact"


def test_context_integrity_detects_truncation(env, mock_server):
    run, results, findings = run_suite(env, ["context_integrity"], mode="truncate",
                                      model="gpt-4o", tier="large")
    result = results.get("context_integrity")
    assert result and result["status"] in ("fail", "warn"), result
    metrics = result["metrics"]
    assert metrics["found_count"] < 3
    assert any("截断" in t for t in titles(findings, "context")), titles(findings, "context")


# ------------------------------------------------------ reasoning downgrade
def test_reasoning_downgrade_is_detected(env, mock_server):
    run, results, findings = run_suite(env, ["reasoning"], mode="chat_only",
                                      model="o3-mini", tier="frontier")
    result = results.get("reasoning")
    assert result and result["status"] in ("fail", "warn"), result
    signals = (result.get("metrics") or {}).get("signals") or {}
    assert signals.get("reasoning_exposed") == "bad", signals
    assert any("推理" in t for t in titles(findings)), titles(findings)


def test_reasoning_healthy_passes(env, mock_server):
    run, results, findings = run_suite(env, ["reasoning"], mode="healthy",
                                      model="o3-mini", tier="frontier")
    result = results.get("reasoning")
    assert result and result["status"] in ("pass", "warn"), result
    signals = (result.get("metrics") or {}).get("signals") or {}
    assert signals.get("reasoning_exposed") == "good", signals
    assert (result["metrics"] or {}).get("final_answer") == 32


# --------------------------------------------------- protocol attestation
def test_protocol_attestation_anthropic_thinking_signature(env, mock_server):
    run, results, findings = run_suite(env, ["protocol_attestation"], mode="healthy",
                                      model="claude-sonnet-4-5",
                                      protocol="anthropic_messages", tier="large")
    result = results.get("protocol_attestation")
    assert result and result["status"] in ("pass", "warn"), result
    signals = (result.get("metrics") or {}).get("signals") or {}
    assert signals.get("thinking_signature") == "good", signals


def test_protocol_attestation_openai_shape(env, mock_server):
    run, results, findings = run_suite(env, ["protocol_attestation"], mode="healthy",
                                      model="gpt-4o-mini", tier="mid")
    result = results.get("protocol_attestation")
    assert result and result["status"] in ("pass", "warn"), result
    signals = (result.get("metrics") or {}).get("signals") or {}
    assert signals.get("id_prefix") == "good", signals


# ------------------------------------------------------------- sub2api
def test_sub2api_fingerprint(env, mock_server, sub2api_surface):
    """sub2api fingerprint must key on /health + /setup/status + public settings."""
    import httpx
    from aichecker.discovery import fingerprints

    async def probe():
        async with httpx.AsyncClient(timeout=5) as client:
            return await fingerprints.probe_sub2api(client, MOCK_URL)

    kind, score, evidence, meta = asyncio.run(probe())
    assert kind.value == "sub2api"
    assert score >= 0.6, (score, [e.probe for e in evidence])
    assert meta.get("needs_setup") is False
    probes = {e.probe for e in evidence}
    assert "GET /health" in probes and "GET /setup/status" in probes
    envelopes = [e for e in evidence if "auth/me" in e.probe]
    assert envelopes and envelopes[0].matched, [e.probe for e in evidence]
    assert "exact sub2api 401 envelope" in envelopes[0].detail


def test_sub2api_adapter_with_admin_key(env, mock_server, sub2api_surface):
    """Admin-key auth (x-api-key: admin-...) must list subscription accounts."""
    from aichecker.adapters import adapter_for
    import mock_upstream

    async def sync():
        adapter = adapter_for("sub2api", MOCK_URL,
                              admin_key=mock_upstream.MOCK_ADMIN_KEY)
        async with adapter:
            channels = await adapter.list_channels()
            logs = await adapter.recent_logs(limit=10)
            pricing = await adapter.pricing_snapshot()
            balance = await adapter.balance_snapshot()
            groups = await adapter.group_multipliers()
            return channels, logs, pricing, balance, groups

    channels, logs, pricing, balance, groups = asyncio.run(sync())
    assert len(channels) == 2, channels
    assert channels[0].kind in ("claude", "gemini")
    assert any("claude-sonnet-4-5" in c.models for c in channels)
    # credentials must never surface
    for channel in channels:
        assert "credential" not in str(channel.model_dump()).lower() or \
            channel.credential_masked == ""
    assert logs and logs[0]["model"] == "gpt-4o-mini"
    assert logs[0]["ratios"].get("rate_multiplier") == 1.0
    assert pricing.get("effective_multiplier") == 1.0
    assert groups[0]["rate_multiplier"] == 1.0


def test_sub2api_jwt_login(env, mock_server, sub2api_surface):
    from aichecker.adapters import adapter_for

    async def sync():
        adapter = adapter_for("sub2api", MOCK_URL, username="admin@local",
                              password="mock-pass")
        async with adapter:
            ok = await adapter.login()
            channels = await adapter.list_channels() if ok else []
            return ok, channels

    ok, channels = asyncio.run(sync())
    assert ok is True
    assert len(channels) == 2


def test_sub2api_billing_inflation_from_usage_logs(env, mock_server, sub2api_surface):
    """The panel's own usage_logs (actual_cost vs cost) must be reconcilable."""
    cfg, store, engine = env
    mock_upstream.set_mode("healthy")
    instance_id = store.upsert_instance(
        kind="sub2api", base_url=MOCK_URL, title="mock sub2api", version="1.4.2",
        source="manual", confidence=0.9, evidence=[], meta={})
    target_id = store.add_target(
        name="mock-sub2api", protocol="openai_chat", base_url=MOCK_URL,
        api_key="sk-test", model="claude-sonnet-4-5",
        declared_model="claude-sonnet-4-5", instance_id=instance_id)
    run_id = asyncio.run(engine.run_and_wait(
        target_id, ["billing"],
        adapter_creds={"admin_key": mock_upstream.MOCK_ADMIN_KEY}, timeout_s=180))
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    billing = results.get("billing")
    assert billing is not None and billing["status"] != "error", billing
    metrics = billing.get("metrics") or {}
    assert metrics.get("panel_logs", {}).get("total") == 1
    assert metrics.get("pricing", {}).get("source") == "sub2api"


@pytest.fixture()
def sub2api_surface():
    mock_upstream.STATE["sub2api_surface"] = True
    yield
    mock_upstream.STATE["sub2api_surface"] = False


# ------------------------------- same-machine, credential-free billing path
def test_billing_via_sqlite_without_credentials(env, mock_server, tmp_path):
    """new-api DB on disk + no admin account: pricing from the `options` table,
    logs with their own ratios, full reconciliation — all without any HTTP."""
    from test_db_lane import make_newapi_db

    cfg, store, engine = env
    db = make_newapi_db(tmp_path / "one-api.db")
    # the panel HTTP address is unreachable on purpose: only the DB matters
    instance_id = store.upsert_instance(
        kind="new-api", base_url="http://127.0.0.1:39999", title="offline panel",
        version="v0.9", source="db-file", confidence=0.8, evidence=[],
        meta={"db_path": str(db)})
    target_id = store.add_target(
        name="sqlite-billing", protocol="openai_chat", base_url="http://127.0.0.1:39999",
        api_key="sk-test", model="gpt-4o-mini", declared_model="gpt-4o-mini",
        instance_id=instance_id)
    run_id = asyncio.run(engine.run_and_wait(target_id, ["billing"], None, None,
                                             timeout_s=120))
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    billing = results.get("billing")
    assert billing and billing["status"] != "error", billing
    metrics = billing["metrics"]
    assert metrics["panel_logs"]["total"] == 2
    assert metrics["pricing"]["source"] == "new-api:options-table"
    assert metrics["our_requests"]["total"] == 0          # we sent nothing
    self_checks = metrics["log_self_consistency"]
    assert self_checks and all(abs(c["ratio"] - 1.0) < 0.05 for c in self_checks)


def test_billing_via_sqlite_detects_inflated_charges(env, mock_server, tmp_path):
    """Same path, but the panel charged 3x its own ratio math."""
    from test_db_lane import make_newapi_db

    cfg, store, engine = env
    db = make_newapi_db(tmp_path / "inflated.db", quota_multiplier=3.0)
    instance_id = store.upsert_instance(
        kind="new-api", base_url="http://127.0.0.1:39999", title="offline panel",
        version="v0.9", source="db-file", confidence=0.8, evidence=[],
        meta={"db_path": str(db)})
    target_id = store.add_target(
        name="sqlite-billing-inflated", protocol="openai_chat",
        base_url="http://127.0.0.1:39999", api_key="sk-test", model="gpt-4o-mini",
        declared_model="gpt-4o-mini", instance_id=instance_id)
    run_id = asyncio.run(engine.run_and_wait(target_id, ["billing"], None, None,
                                             timeout_s=120))
    results = {r["check_id"]: r for r in store.list_results(run_id)}
    findings = store.list_findings(run_id=run_id, limit=100)
    billing = results.get("billing")
    assert billing and billing["status"] == "fail", billing
    assert any("自证扣费高于" in f["title"] for f in findings), [f["title"] for f in findings]


# ------------------------------------------------- new-api user-scope path
def test_newapi_user_scope_fallback(env, mock_server):
    """With only a normal user account, the adapter still enumerates what the
    key can use (degraded channel view) and reads self-scope logs."""
    import mock_upstream
    from aichecker.adapters import adapter_for

    mock_upstream.set_mode("user_scope")
    try:
        async def sync():
            adapter = adapter_for("new-api", MOCK_URL, username="root",
                                  password="123456")
            async with adapter:
                channels = await adapter.list_channels()
                logs = await adapter.recent_logs(limit=5)
                return channels, logs

        channels, logs = asyncio.run(sync())
    finally:
        mock_upstream.set_mode("healthy")

    assert len(channels) == 1, channels
    assert channels[0].kind == "new-api-user-scope"
    assert channels[0].raw["degraded"] is True
    assert "gpt-4o-mini" in channels[0].models
    assert logs and logs[0]["model"] == "gpt-4o-mini"
    assert logs[0]["ratios"]["model_ratio"] == 0.075


# ------------------------------------------------------- core / extended suites
def test_core_default_suite_completes_with_small_budget(env, mock_server):
    from aichecker.checks import default_suite
    cfg, store, engine = env
    assert default_suite() == [
        "fingerprint", "injection", "token_audit", "cache", "billing", "iq",
    ]
    mock_upstream.set_mode("healthy")
    tid = store.add_target(name="default-core", protocol="openai_chat", base_url=MOCK_URL,
                           api_key="sk-test", model="gpt-4o-mini", declared_model="gpt-4o-mini")
    rid = asyncio.run(engine.run_and_wait(tid, timeout_s=120))
    run = store.get_run(rid)
    results = {r["check_id"]: r for r in store.list_results(rid)}
    # No panel data source: cancel billing rather than retaining an untested
    # card. The remaining core checks still run to completion.
    assert run["status"] == "done"
    assert set(results) == set(default_suite()) - {"billing"}
    assert [item["check_id"] for item in run["summary"]["cancelled_checks"]] == ["billing"]
    assert run["summary"]["coverage"]["requested"] == 5
    assert all(r["status"] != "error" for r in results.values()), {
        cid: r["summary"] for cid, r in results.items() if r["status"] == "error"}
    assert not any(r["status"] == "skipped" for r in results.values())
    assert 0 < run["requests_used"] <= 80
    assert "overall_score" not in run["summary"]
    assert run["summary"]["conclusion"]
    from aichecker.engine.reporting import public_run
    report = public_run(run, list(results.values()))
    cards = {card["check_id"]: card for card in report["summary"]["cards"]}
    assert cards["fingerprint"]["value"] == 100
    assert cards["iq"]["value"] is not None
    assert cards["iq"]["unit"] == "/100"
    assert abs(cards["injection"]["value"]) < 15


@pytest.mark.parametrize("mode", ["inject", "inflate"])
def test_numeric_injection_separates_fixed_offset_and_byte_slope(env, mock_server, mode):
    from aichecker.engine.reporting import public_result
    _, results, _ = run_suite(env, ["injection", "token_audit"], mode=mode)
    injection = public_result(results["injection"])["display"]
    token = public_result(results["token_audit"])["display"]
    assert injection["unit"] == "token"
    assert token["value"] is not None and token["value"] > 0, token
    offset = results["injection"]["metrics"]["prompt_offset"]
    assert offset["slope_unit"] == "token/byte"
    assert injection["value"] == pytest.approx(offset["constant_overhead_tokens"], abs=0.1)
    if mode == "inflate":
        assert 40 <= injection["value"] <= 60, injection
        assert offset["input_slope"] == pytest.approx(0.75, abs=0.03), offset
    else:
        assert 380 <= injection["value"] <= 400, injection
        assert offset["input_slope"] == pytest.approx(0.5, abs=0.03), offset


def test_all_checks_remain_available_explicitly(env, mock_server):
    from aichecker.checks import all_checks
    suite = [c.check_id for c in all_checks()]
    assert len(suite) == 20
    run, results, _ = run_suite(env, suite, mode="healthy", tier="mid")
    assert run["status"] in {"done", "partial", "failed"}, run.get("error")
    cancelled = {item["check_id"] for item in run["summary"]["cancelled_checks"]}
    assert cancelled == {"billing"}
    assert set(results) == set(suite) - cancelled
    errors = {cid: r["summary"] for cid, r in results.items() if r["status"] == "error"}
    assert not errors, errors
    skipped = [cid for cid, r in results.items() if r["status"] == "skipped"]
    if skipped:
        assert run["status"] == "partial"
        assert run["summary"]["overall_status"] != "pass"
        assert run["summary"]["coverage"]["skipped"] == len(skipped)
    assert all(r["summary"] for r in results.values())
    assert 0 < run["requests_used"] <= 700
    assert "overall_score" not in run["summary"]



def test_sub2api_compliance_gate_is_handled(env, mock_server, sub2api_surface):
    """Fork behaviour: /admin/* returns 423 until the operator acknowledges the
    deployment compliance commitment.  Auth must still succeed (via
    /api/v1/auth/me) and the failure must be explained, not misreported as a
    login error."""
    import mock_upstream
    from aichecker.adapters import adapter_for

    mock_upstream.set_mode("compliance_gate")
    try:
        async def probe():
            adapter = adapter_for("sub2api", MOCK_URL,
                                  admin_key=mock_upstream.MOCK_ADMIN_KEY)
            async with adapter:
                ok = await adapter.login()
                channels = await adapter.list_channels()
                return ok, channels, adapter.last_error, adapter.compliance_required

        ok, channels, last_error, gated = asyncio.run(probe())
    finally:
        mock_upstream.set_mode("healthy")

    assert ok is True, "a valid admin token must authenticate despite the gate"
    assert gated is True
    assert channels == []
    assert "合规" in (last_error or ""), last_error
