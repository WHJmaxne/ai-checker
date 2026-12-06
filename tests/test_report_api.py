"""Public report, validation and credential round-trip API regressions."""
from copy import deepcopy
import importlib
import json

import pytest
from fastapi.testclient import TestClient

from aichecker.config import Config, DEFAULTS
from aichecker.store import Store


@pytest.fixture()
def api(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "audit.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data, tmp_path / "config.yaml")
    store = Store(cfg)
    module = importlib.import_module("aichecker.web.app")
    monkeypatch.setattr(module, "cfg", cfg)
    monkeypatch.setattr(module, "store", store)
    return TestClient(module.app), store, cfg, module


def target(store):
    return store.add_target(name="test", base_url="http://127.0.0.1:9099",
                            model="test-model", protocol="openai_chat", api_key="test-key")


def test_core_preset_and_check_catalog(api):
    client, _, _, _ = api
    catalog = client.get("/api/checks").json()
    assert catalog["default_suite"] == [
        "fingerprint", "injection", "token_audit", "cache", "billing", "iq",
    ]
    assert {c["check_id"] for c in catalog["checks"] if c["default_suite"]} == set(catalog["default_suite"])
    preset = next(p for p in client.get("/api/presets").json()["presets"] if p["id"] == "core")
    assert preset["suite"] == catalog["default_suite"]
    assert preset["options"]["max_requests"] == 80


@pytest.mark.parametrize("payload", [
    {"suite": []}, {"suite": "iq"}, {"suite": ["not-a-check"]}, {"suite": [1]},
    {"overrides": []}, {"overrides": {"max_requests": 0}},
    {"overrides": {"max_requests": True}}, {"overrides": {"max_tokens": -2}},
    {"preset": "not-a-preset"},
])
def test_invalid_run_is_rejected_before_start(api, payload):
    client, store, _, _ = api
    tid = target(store)
    response = client.post(f"/api/targets/{tid}/run", json=payload)
    assert response.status_code == 400, response.text
    assert store.list_runs() == []


@pytest.mark.parametrize("fields", [
    {"base_url": "file:///etc/passwd"}, {"base_url": "https://user:secret@example.com"},
    {"base_url": "http://"}, {"base_url": "https://example.com?key=secret"},
    {"model": "   "}, {"protocol": "invalid"}, {"headers": []},
    {"headers": {"X-Test": 3}}, {"enabled": "maybe"},
])
def test_invalid_target_fields(api, fields):
    client, store, _, _ = api
    payload = {"base_url": "http://127.0.0.1:9099", "model": "test-model", **fields}
    assert client.post("/api/targets", json=payload).status_code == 400
    tid = target(store)
    assert client.patch(f"/api/targets/{tid}", json=fields).status_code == 400


def test_nested_credentials_not_returned(api):
    client, store, _, _ = api
    tid = store.add_target(base_url="https://example.com", model="m", api_key="secret-primary",
                           headers={"Authorization": "Bearer secret-header", "X-Api-Key": "secret-header-key"},
                           extra={"nested": {"access_token": "secret-extra"}})
    store.upsert_instance("new-api", "http://127.0.0.1:3000",
                          meta={"admin_key": "secret-admin", "nested": {"password": "secret-password"}})
    response = client.get("/api/targets").text + client.get("/api/instances").text
    for secret in ("secret-primary", "secret-header", "secret-header-key", "secret-extra", "secret-admin", "secret-password"):
        assert secret not in response
    assert store.get_target(tid)["headers"]["Authorization"] == "Bearer secret-header"
    masked = client.get("/api/targets").json()["targets"][0]
    assert client.patch(f"/api/targets/{tid}", json={"headers": masked["headers"]}).status_code == 200
    assert store.get_target(tid)["headers"]["Authorization"] == "Bearer secret-header"


def test_masked_configuration_round_trip_preserves_secret(api):
    client, _, cfg, _ = api
    cfg.data["judge"]["api_key"] = "real-secret-for-judge"
    masked = client.get("/api/config").json()["config"]
    assert masked["judge"]["api_key"] == "<set>"
    masked["engine"]["max_requests_per_run"] = 90
    assert client.put("/api/config", json={"config": masked}).status_code == 200
    assert cfg.data["judge"]["api_key"] == "real-secret-for-judge"
    assert cfg.data["engine"]["max_requests_per_run"] == 90


def test_historical_report_and_export_have_no_scores(api):
    client, store, _, _ = api
    tid = target(store)
    rid = store.create_run(tid, ["iq"], {})
    store.update_run(rid, status="done", summary={"overall_status": "warn", "overall_score": 62,
                                                 "risk_grade": "C", "checks": [{"check_id": "iq", "score": 62}]})
    store.add_result(rid, "iq", "能力验证", "warn", 62, 0.8, "得分 62/100", {"score": 62, "passed": 2, "total": 3}, 5)
    store.add_probe_record(run_id=rid, response_excerpt="refresh_token=private-response-secret",
                           payload={"headers": {"Authorization": "Bearer private-header-secret"}})
    for path in ("/api/runs", f"/api/runs/{rid}", f"/api/runs/{rid}/export"):
        response = client.get(path)
        assert response.status_code == 200
        payload = json.loads(response.text)
        text = json.dumps(payload, ensure_ascii=False)
        for field in ('"score"', '"overall_score"', '"risk_grade"', '"confidence"'):
            assert field not in text
        assert "得分 62" not in text
        assert "private-response-secret" not in text
        assert "private-header-secret" not in text
    detail = client.get(f"/api/runs/{rid}").json()
    assert detail["run"]["summary"]["conclusion"]
    assert detail["results"][0]["metrics"]["passed"] == 2


def test_chanshui_report_route_exposes_compatible_verdict_and_redacts_credentials(api):
    client, store, _, _ = api
    tid = target(store)
    rid = store.create_run(tid, ["iq", "deepseek_official"], {})
    store.update_run(rid, status="partial", created_at=100.0,
                     summary={"overall_status": "warn", "checks": []})
    store.add_result(rid, "iq", "推理能力", "pass", 84, 0.9, "检测完成。",
                     {"items_total": 9, "passed": 8}, 10, 2, 20)
    store.add_result(rid, "deepseek_official", "DeepSeek 兼容性", "skipped", None, 0,
                     "仅适用于 DeepSeek 模型。", {"reason": "model family mismatch"}, 0, 0, 0)
    store.add_probe_record(run_id=rid, probe_id="p1", purpose="iq:q1", ok=True,
                           latency_ms=123, response_excerpt="Bearer report-private-secret")

    response = client.get(f"/api/runs/{rid}/chanshui")
    assert response.status_code == 200
    report = response.json()["report"]
    assert report["status"] == "partial"
    assert report["model"] == "test-model"
    assert report["expires_at"] is None
    assert report["probes"] == [{"id": "p1", "name": "iq:q1", "status": "done", "ms": 123}]
    verdict = report["verdict"]
    assert verdict["iq"]["score"] == 84
    assert verdict["deepseek_official"]["status"] == "skipped"
    assert verdict["total"]["score"] == 84
    assert verdict["total"]["max"] == 100
    assert verdict["integrity"]["status"] == "unknown"
    assert verdict["integrity"]["coverage"] == 0
    assert "report-private-secret" not in response.text


def test_missing_cancel_is_not_silent_success(api):
    client, _, _, _ = api
    assert client.post("/api/runs/9999/cancel").status_code == 404


@pytest.mark.parametrize("payload", [
    {"target_ids": [1], "interval_minutes": -1},
    {"target_ids": [1], "interval_minutes": True},
    {"target_ids": [1], "suite": ["missing"]},
    {"target_ids": [True]},
])
def test_invalid_schedule_does_not_start_background_work(api, payload):
    client, store, _, _ = api
    target(store)
    assert client.post("/api/schedules", json=payload).status_code == 400
    assert store.list_schedules() == []


@pytest.mark.asyncio
async def test_scheduler_stop_handles_cancellation(api):
    _, store, cfg, _ = api
    from aichecker.engine.scheduler import Scheduler
    scheduler = Scheduler(cfg, store, object())
    scheduler.start()
    await scheduler.stop()
    assert scheduler._task is None
