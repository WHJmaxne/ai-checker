"""Account -> upstream-direct target tests (no panel key, no relay involved)."""
from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aichecker.probes.account_targets import (  # noqa: E402
    account_models,
    account_to_target,
    extract_upstream_credentials,
    mask_secret,
    protocol_for,
)


# ------------------------------------------------------------- unit: mapping
def test_extract_credentials_variants():
    a = extract_upstream_credentials({
        "credentials": {"api_key": "sk-abc", "base_url": "https://api.deepseek.com"}})
    assert a["base_url"] == "https://api.deepseek.com" and a["api_key"] == "sk-abc"
    assert a["key_source"] == "api_key" and a["base_source"] == "base_url"

    b = extract_upstream_credentials({"credentials": {"apiKey": "k2", "baseUrl": "https://x.ai"}})
    assert b["api_key"] == "k2" and b["key_source"] == "apiKey"

    c = extract_upstream_credentials({
        "credentials": {"access_token": "oauth-token"},
        "platform": "anthropic"})
    assert c["api_key"] == "oauth-token"
    assert c["base_url"] == "https://api.anthropic.com"        # platform default
    assert c["base_source"] == "platform-default"

    d = extract_upstream_credentials({"credentials": {}, "platform": "unknownplat"})
    assert d["missing"] and not d["api_key"]


def test_protocol_inference():
    assert protocol_for("https://api.anthropic.com", "anthropic") == "anthropic_messages"
    assert protocol_for("https://relay.example.com/anthropic", "custom") == "anthropic_messages"
    assert protocol_for("https://api.deepseek.com", "deepseek") == "openai_chat"
    assert protocol_for("http://127.0.0.1:9099", "openai", "openai_chat") == "openai_chat"


def test_account_models_sources():
    assert account_models({"extra": {"models": ["a", "b"]}}) == ["a", "b"]
    assert account_models({"credentials": {"models": "x,y"}}) == ["x", "y"]
    assert account_models({"models": ["z"]}) == ["z"]
    assert account_models({}) == []


def test_account_to_target_happy_path():
    plan = account_to_target({
        "id": 11, "name": "claude-pool", "platform": "anthropic", "type": "apikey",
        "credentials": {"api_key": "sk-ant-x", "base_url": "https://api.anthropic.com"},
        "extra": {"models": ["claude-sonnet-4-5"]},
    }, instance_id=1)
    assert plan["ok"] is True
    assert plan["base_url"] == "https://api.anthropic.com"
    assert plan["protocol"] == "anthropic_messages"
    assert plan["model"] == "claude-sonnet-4-5"
    assert plan["extra"]["source"] == "panel-account"
    assert plan["extra"]["upstream_direct"] is True
    assert plan["extra"]["credential_sources"]["key"] == "api_key"


def test_account_to_target_reports_reasons():
    no_creds = account_to_target({"id": 1, "name": "n", "credentials": {},
                                  "platform": "unknown", "extra": {"models": ["m"]}})
    assert no_creds["ok"] is False and "base_url" in no_creds["reason"]

    no_model = account_to_target({
        "id": 2, "name": "n2", "platform": "deepseek",
        "credentials": {"api_key": "k", "base_url": "https://api.deepseek.com"}})
    assert no_model["ok"] is False and "模型" in no_model["reason"]
    # model can be forced
    forced = account_to_target({
        "id": 2, "name": "n2", "platform": "deepseek",
        "credentials": {"api_key": "k", "base_url": "https://api.deepseek.com"}},
        model="deepseek-chat")
    assert forced["ok"] is True and forced["model"] == "deepseek-chat"


def test_mask_secret():
    assert mask_secret("sk-1234567890abcdef") == "sk-1...cdef"
    assert mask_secret("short") == "*****"
    assert mask_secret("") == ""


# --------------------------------------------------- e2e: mock panel accounts
MOCK_URL = "http://127.0.0.1:9098"


@pytest.fixture(scope="module")
def mock_server():
    import threading
    import time
    import uvicorn
    import mock_upstream

    config = uvicorn.Config(mock_upstream.app, host="127.0.0.1", port=9098, log_level="error")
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
    import os

    from aichecker.config import load_config
    from aichecker.store import Store

    adapters_dir = tmp_path / "adapters"
    adapters_dir.mkdir(exist_ok=True)
    previous = os.environ.get("AICHECKER_ADAPTERS_DIR")
    os.environ["AICHECKER_ADAPTERS_DIR"] = str(adapters_dir)
    cfg = load_config()
    cfg.data["storage"]["db_path"] = str(tmp_path / "t.db")
    store = Store(cfg)
    yield cfg, store
    if previous is None:
        os.environ.pop("AICHECKER_ADAPTERS_DIR", None)
    else:
        os.environ["AICHECKER_ADAPTERS_DIR"] = previous


def test_http_lane_accounts_become_upstream_targets(env, mock_server):
    """Targets must point at the UPSTREAM (base_url from the account), never at
    the panel, and credentials must be masked in the report."""
    import mock_upstream
    from aichecker.adapters import adapter_for
    from aichecker.engine.accounts import create_targets_from_accounts

    cfg, store = env
    mock_upstream.STATE["sub2api_surface"] = True
    instance_id = store.upsert_instance(
        kind="sub2api", base_url=mock_server, title="mock", version="1",
        source="manual", confidence=0.9, evidence=[], meta={})

    async def go():
        adapter = adapter_for("sub2api", mock_server,
                              admin_key=mock_upstream.MOCK_ADMIN_KEY)
        async with adapter:
            return await create_targets_from_accounts(store, instance_id, adapter)

    try:
        report = asyncio.run(go())
    finally:
        mock_upstream.STATE["sub2api_surface"] = False

    assert report["ok"] is True and report["accounts_total"] == 2, report
    targets = store.list_targets()
    assert len(targets) == 2
    urls = sorted(t["base_url"] for t in targets)
    assert urls == ["https://api.anthropic.com", "https://api.deepseek.com"], urls
    by_url = {t["base_url"]: t for t in targets}
    assert by_url["https://api.anthropic.com"]["protocol"] == "anthropic_messages"
    assert by_url["https://api.deepseek.com"]["protocol"] == "openai_chat"
    # the upstream key is stored on the target but never echoed back
    assert by_url["https://api.anthropic.com"]["api_key"] == "sk-ant-upstream-1111"
    assert "sk-ant-upstream-1111" not in str(report)
    masked = report["created"][0]["api_key_masked"]
    assert masked == "sk-a...1111", masked      # 4 leading + 4 trailing only
    # instance linkage + provenance
    assert all(t["instance_id"] == instance_id for t in targets)
    assert by_url["https://api.deepseek.com"]["extra"]["source"] == "panel-account"


def test_web_accounts_endpoint_masks_and_marks_probeable(env, mock_server):
    """GET /api/instances/{id}/accounts must mask keys and flag probeability."""
    import importlib
    import mock_upstream
    from fastapi.testclient import TestClient

    cfg, store = env
    mock_upstream.STATE["sub2api_surface"] = True
    store.upsert_instance(kind="sub2api", base_url=mock_server, title="mock",
                          version="1", source="manual", confidence=0.9,
                          evidence=[], meta={})
    app_mod = importlib.import_module("aichecker.web.app")
    # point the app's store at our temp store
    app_mod.store = store
    client = TestClient(getattr(app_mod, "app"))
    try:
        resp = client.post("/api/instances/1/accounts",
                           json={"admin_key": mock_upstream.MOCK_ADMIN_KEY})
    finally:
        mock_upstream.STATE["sub2api_surface"] = False
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total"] == 2
    for account in data["accounts"]:
        assert account["probeable"] is True
        assert "..." in account["api_key_masked"]
        assert account["api_key_masked"].startswith("sk-")
        assert account["key_source"] == "api_key"
        assert account["base_url"].startswith("https://api.")
        # never the full secret
        assert account["api_key_masked"] not in ("sk-ant-upstream-1111",
                                                 "sk-ds-upstream-2222")
    assert "sk-ant-upstream-1111" not in resp.text


# ---------------------------------------------- lane preference (db vs api)
def test_adapter_preference_default_and_env_override(monkeypatch):
    import os
    from aichecker.config import load_config
    from aichecker.adapters.base import adapter_preference

    monkeypatch.delenv("AICHECKER_ADAPTER_PREFERENCE", raising=False)
    load_config(reload=True)
    assert adapter_preference() == "db_first"          # default: DB first

    monkeypatch.setenv("AICHECKER_ADAPTER_PREFERENCE", "api_first")
    load_config(reload=True)
    assert adapter_preference() == "api_first"

    monkeypatch.setenv("AICHECKER_ADAPTER_PREFERENCE", "nonsense")
    load_config(reload=True)
    assert adapter_preference() == "db_first"          # invalid -> safe default
    load_config(reload=True)


def test_sub2api_db_first_does_not_touch_http(monkeypatch):
    """db_first (default): the PG lane answers and no HTTP call is attempted."""
    from aichecker.adapters import sub2api as mod

    monkeypatch.setattr(mod, "_table_columns", lambda dsn, table: {"id"})
    monkeypatch.setattr(mod, "_pg_usage_logs",
                        lambda dsn, since, limit: [{"model": "m", "quota": 1.0}])
    monkeypatch.setattr(mod, "adapter_preference", lambda: "db_first")

    async def run():
        adapter = mod.Sub2ApiAdapter("http://127.0.0.1:1")
        adapter.pg_dsn = "postgresql://u:p@127.0.0.1:1/db"

        async def _no_http():
            raise AssertionError("HTTP lane must not be used under db_first")
        adapter.ensure_session = _no_http        # type: ignore[assignment]
        return await adapter.recent_logs(0, 5), dict(adapter.pg_used)

    rows, lanes = asyncio.run(run())
    assert rows and lanes["usage_logs"] == "db_first"


def test_sub2api_api_first_falls_back_to_db(monkeypatch):
    """api_first: try the API, but never lose the audit when it is gated."""
    from aichecker.adapters import sub2api as mod

    monkeypatch.setattr(mod, "_table_columns", lambda dsn, table: {"id"})
    monkeypatch.setattr(mod, "_pg_usage_logs",
                        lambda dsn, since, limit: [{"model": "m", "quota": 2.0}])
    monkeypatch.setattr(mod, "adapter_preference", lambda: "api_first")

    async def run():
        adapter = mod.Sub2ApiAdapter("http://127.0.0.1:1")
        adapter.pg_dsn = "postgresql://u:p@127.0.0.1:1/db"

        async def _no_session():
            return False                          # API unavailable (e.g. 423 gate)
        adapter.ensure_session = _no_session      # type: ignore[assignment]
        return await adapter.recent_logs(0, 5), dict(adapter.pg_used)

    rows, lanes = asyncio.run(run())
    assert rows and lanes["usage_logs"] == "api_first→db_fallback"
