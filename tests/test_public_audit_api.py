from __future__ import annotations

import base64
import json
import time
from copy import deepcopy
import importlib

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import load_der_public_key
from fastapi.testclient import TestClient

from aichecker.config import Config, DEFAULTS
from aichecker.store import Store

web = importlib.import_module("aichecker.web.app")


class FakePublicEngine:
    def __init__(self, _cfg, store):
        self.store = store

    async def run_and_wait(self, target_id, suite, _overrides, **_kwargs):
        run_id = self.store.create_run(target_id, suite, {})
        for check_id in suite:
            status = "pass" if check_id == "iq" else "inconclusive"
            metrics = ({"score": 100, "max_score": 100, "items_total": 1,
                        "items": [{"id": "Q1", "family": "logic", "state": "passed",
                                   "score": 100, "max_score": 100, "duration_ms": 1}]}
                       if check_id == "iq" else {})
            self.store.add_result(run_id, check_id, check_id, status,
                                  100 if check_id == "iq" else None, 0.8,
                                  "mock result", metrics, 1, 1, 10)
        self.store.update_run(run_id, status="done", finished_at=time.time(),
                              summary={"overall_status": "pass", "conclusion": "mock done"})
        return run_id

    async def shutdown(self):
        return None


def _sealed_payload(public_key_der: str, payload: dict) -> dict:
    public_key = load_der_public_key(base64.b64decode(public_key_der))
    aes_key = b"K" * 32
    nonce = b"N" * 12
    plaintext = json.dumps(payload).encode("utf-8")
    encrypted_key = public_key.encrypt(
        aes_key,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),
                    algorithm=hashes.SHA256(), label=None),
    )
    ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext, None)
    return {"v": 1,
            "ek": base64.b64encode(encrypted_key).decode("ascii"),
            "iv": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ciphertext).decode("ascii")}


def _client(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "main.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data, tmp_path / "config.yaml")
    st = Store(cfg)
    monkeypatch.setattr(web, "cfg", cfg)
    monkeypatch.setattr(web, "store", st)
    monkeypatch.setattr(web, "Engine", FakePublicEngine)
    async def allow_public_host(_parsed):
        return ["93.184.216.34"]
    monkeypatch.setattr(web, "_require_public_destination", allow_public_host)
    app_instance = web.create_app()
    return TestClient(app_instance), st


def _poll(client, poll_url):
    for _ in range(100):
        response = client.get(poll_url)
        assert response.status_code == 200, response.text
        payload = response.json()
        if payload["status"] in {"done", "partial", "failed", "cancelled"}:
            return payload
        time.sleep(0.01)
    raise AssertionError("public audit did not finish")


def test_public_metadata_and_plain_json_compatibility(tmp_path, monkeypatch):
    client, _ = _client(tmp_path, monkeypatch)
    index = client.get("/api/v1").json()
    assert index["sections"] == list(web._PUBLIC_SECTION_ORDER)
    assert index["retention"] == "24h memory, dropped on restart"
    assert client.get("/api/v1/openapi.json").json()["openapi"] == "3.1.0"

    response = client.post("/api/v1/audits", json={
        "base_url": "https://gateway.example/v1",
        "api_key": "sk-plain-compatible", "model": "gpt-4o-mini",
        "sections": "",  # Reference treats an empty section string as all.
    })
    accepted = response.json()
    assert accepted["sections"] == [section for section in web._PUBLIC_SECTION_ORDER
                                     if section not in {"thinking", "deepseek_official", "kimi_kvv"}]
    assert {item["id"] for item in accepted["skipped"]} == {
        "thinking", "deepseek_official", "kimi_kvv"}
    assert "sk-plain-compatible" not in response.text
    _poll(client, accepted["poll_url"])


def test_public_audit_accepts_encrypted_body_and_keeps_key_out_of_history(tmp_path, monkeypatch):
    client, main_store = _client(tmp_path, monkeypatch)
    public_key = client.get("/api/seal").json()
    assert public_key["alg"] == "RSA-OAEP-256+A256GCM"
    body = {"base_url": "https://gateway.example/v1", "api_key": "sk-public-secret",
            "model": "gpt-4o-mini", "protocol": "openai", "timeout": 20,
            "sections": ["iq"]}
    response = client.post("/api/v1/audits", json=_sealed_payload(public_key["spki"], body))

    assert response.status_code == 202
    accepted = response.json()
    assert accepted["sections"] == ["iq"]
    assert "sk-public-secret" not in response.text
    report = _poll(client, accepted["poll_url"])
    assert report["status"] == "done"
    assert report["model"] == "gpt-4o-mini"
    assert report["verdict"]["iq"]["score"] == 100
    assert len(report["probes"]) == 1
    assert "sk-public-secret" not in json.dumps(report)
    assert main_store.list_targets() == []
    assert main_store.list_runs() == []


def test_public_api_validates_then_rate_limits_and_does_not_accept_bad_envelope(tmp_path, monkeypatch):
    client, _ = _client(tmp_path, monkeypatch)
    public_key = client.get("/api/seal").json()
    payload = {"base_url": "https://gateway.example/v1", "api_key": "sk-test",
               "model": "gpt-4o-mini", "sections": ["iq"]}

    bad = client.post("/api/v1/audits", json={"v": 1, "ek": "!", "iv": "!", "ct": "!"})
    assert bad.status_code == 400
    oversized = client.post("/api/v1/audits", content=b"{" + b" " * (97 * 1024),
                            headers={"Content-Type": "application/json"})
    assert oversized.status_code == 400
    invalid_model = client.post("/api/v1/audits", json={**payload, "model": ""})
    assert invalid_model.status_code == 400

    accepted = client.post("/api/v1/audits", json=_sealed_payload(public_key["spki"], payload))
    assert accepted.status_code == 202
    limited = client.post("/api/v1/audits", json=_sealed_payload(public_key["spki"], payload))
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0


def test_public_sections_report_model_specific_skips_and_empty_inapplicable_rejected():
    selected, skipped = web._public_sections(
        ["fingerprint", "thinking", "deepseek_official", "kimi_kvv"],
        "gpt-4o-mini", "openai")
    assert selected == ["fingerprint"]
    assert {item["id"] for item in skipped} == {"thinking", "deepseek_official", "kimi_kvv"}
    try:
        web._public_sections(["thinking"], "gpt-4o-mini", "openai")
    except ValueError as exc:
        assert "no applicable" in str(exc)
    else:
        raise AssertionError("all-inapplicable public section request must fail")
