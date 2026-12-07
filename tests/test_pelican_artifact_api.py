"""Authenticated, run-scoped access to unmodified generated HTML."""
from copy import deepcopy
import importlib

import pytest
from fastapi.testclient import TestClient

from aichecker.config import Config, DEFAULTS
from aichecker.store import Store


@pytest.fixture()
def api(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "artifacts.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    data["server"] = {"api_token": "artifact-test-token"}
    cfg = Config(data, tmp_path / "config.yaml")
    store = Store(cfg)
    web = importlib.import_module("aichecker.web.app")
    monkeypatch.setattr(web, "cfg", cfg)
    monkeypatch.setattr(web, "store", store)
    return TestClient(web.app), store


def _run(store):
    target_id = store.add_target(name="local", base_url="http://127.0.0.1:9099",
                                 model="local", api_key="test-only")
    return store.create_run(target_id, ["pelican"], {})


def test_artifact_requires_auth_and_is_scoped_to_run_and_check(api):
    client, store = api
    run_id = _run(store)
    other_run_id = _run(store)
    artifact_id = store.add_artifact(run_id, "pelican", "<!doctype html><html></html>")
    unrelated_id = store.add_artifact(run_id, "other", "not pelican")
    path = f"/api/runs/{run_id}/artifacts/{artifact_id}"
    headers = {"Authorization": "Bearer artifact-test-token"}
    assert client.get(path).status_code == 401
    assert client.get(path + "/download").status_code == 401
    assert client.get(path, headers=headers).status_code == 200
    assert client.get(f"/api/runs/{other_run_id}/artifacts/{artifact_id}",
                      headers=headers).status_code == 404
    assert client.get(f"/api/runs/{run_id}/artifacts/{unrelated_id}",
                      headers=headers).status_code == 404
    assert client.get(f"/api/runs/{run_id}/artifacts/999999",
                      headers=headers).status_code == 404
    assert client.get(f"/api/runs/999999/artifacts/{artifact_id}",
                      headers=headers).status_code == 404


def test_artifact_source_round_trips_and_download_is_not_active_html(api):
    client, store = api
    run_id = _run(store)
    source = ('<!doctype html><html><head><style>svg{width:100%}</style></head>'
              '<body><svg xmlns="http://www.w3.org/2000/svg"><text>'
              '鹈鹕 &lt;source&gt; api_key=synthetic-example'
              '</text></svg><script>window.example="source"</script></body></html>')
    artifact_id = store.add_artifact(run_id, "pelican", source)
    headers = {"Authorization": "Bearer artifact-test-token"}
    path = f"/api/runs/{run_id}/artifacts/{artifact_id}"
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    artifact = response.json()["artifact"]
    assert artifact["content"] == source
    assert artifact["media_type"].startswith("text/html")
    assert artifact["filename"].endswith(".html")
    assert artifact["bytes"] == len(source.encode("utf-8"))
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"

    download = client.get(path + "/download", headers=headers)
    assert download.status_code == 200
    assert download.content == source.encode("utf-8")
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["cache-control"] == "no-store"
    assert download.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in download.headers["content-security-policy"]

    listing = client.get("/api/runs", headers=headers)
    assert source not in listing.text
    assert "synthetic-example" not in listing.text
