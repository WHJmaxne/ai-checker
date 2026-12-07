"""Backend pagination contract tests.

These tests intentionally exercise both opt-in page responses and historical
limit/full-list calls.  The fixture points the existing global app objects at
a temporary database and never starts a network adapter.
"""
from __future__ import annotations

from copy import deepcopy
import importlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from aichecker.config import Config, DEFAULTS
from aichecker.store import Store


@pytest.fixture()
def api(tmp_path, monkeypatch):
    data = deepcopy(DEFAULTS)
    data["storage"] = {
        "db_path": str(tmp_path / "pagination.db"),
        "evidence_dir": str(tmp_path / "evidence"),
    }
    data["server"] = {"api_token": ""}
    cfg = Config(data, tmp_path / "config.yaml")
    store = Store(cfg)
    module = importlib.import_module("aichecker.web.app")
    monkeypatch.setattr(module, "cfg", cfg)
    monkeypatch.setattr(module, "store", store)
    return TestClient(module.app), store, module


def _seed(api):
    client, store, _ = api
    target_id = store.add_target(
        name="seed-target", base_url="https://upstream.example/v1",
        model="seed-model", api_key="sk-plain-secret",
    )
    run_ids = []
    for index in range(7):
        run_id = store.create_run(target_id, ["seed"], {})
        store.update_run(run_id, status="done", progress=100,
                         summary={"overall_status": "pass"})
        store.add_result(run_id, f"check-{index}", "Result", "pass", 100, 1,
                         "done", {"items_total": 1, "passed": 1}, 1)
        run_ids.append(run_id)
    return client, store, target_id, run_ids[-1]


def _seed_large_records(store: Store, run_id: int, target_id: int,
                        findings_count: int = 2005, probes_count: int = 5005):
    now = time.time()
    with store.conn() as con:
        con.executemany(
            "INSERT INTO findings(run_id, target_id, check_id, severity, category, "
            "title, detail, evidence, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            [
                (run_id, target_id, "bulk", "warn" if index % 2 else "info",
                 "security", f"finding-{index}",
                 f"api_key=private-finding-{index}",
                 json.dumps({"Authorization": f"Bearer private-{index}"}),
                 now + index)
                for index in range(findings_count)
            ],
        )
        con.executemany(
            "INSERT INTO probe_records(run_id, target_id, probe_id, purpose, payload, "
            "response_excerpt, created_at) VALUES(?,?,?,?,?,?,?)",
            [
                (run_id, target_id, f"probe-{index}", "bulk",
                 json.dumps({"api_key": f"private-probe-{index}"}),
                 f"Bearer private-probe-{index}", now + index)
                for index in range(probes_count)
            ],
        )


def test_runs_pages_are_stable_and_legacy_limit_is_unchanged(api):
    client, store, _, _ = _seed(api)

    first = client.get("/api/runs", params={"page_size": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert {"runs", "total", "page", "page_size", "pages"} <= set(body)
    assert body["total"] == 7
    assert body["page"] == 1
    assert body["page_size"] == 2
    assert body["pages"] == 4

    collected = []
    for page in range(1, body["pages"] + 1):
        response = client.get("/api/runs", params={"page": page, "page_size": 2})
        assert response.status_code == 200
        collected.extend(row["id"] for row in response.json()["runs"])
    assert len(collected) == body["total"]
    assert len(set(collected)) == body["total"]
    assert collected == [row["id"] for row in store.list_runs(limit=None)]

    clamped = client.get("/api/runs", params={"page": 999, "page_size": 2})
    assert clamped.status_code == 200
    assert clamped.json()["page"] == body["pages"]
    assert clamped.json()["runs"] == client.get(
        "/api/runs", params={"page": body["pages"], "page_size": 2}
    ).json()["runs"]

    legacy = client.get("/api/runs", params={"limit": 2})
    assert legacy.status_code == 200
    assert len(legacy.json()["runs"]) == 2
    assert "page" not in legacy.json()

    for params in ({"page": 0}, {"page_size": 101}, {"page": "not-a-number"}):
        assert client.get("/api/runs", params=params).status_code == 422


def test_target_history_filters_before_paging_and_survives_target_changes(api):
    client, store, _ = api
    targets = [store.add_target(
        name=f"same-upstream-{index}", base_url="https://upstream.example/v1",
        model="same-model", api_key=f"history-private-key-{index}",
    ) for index in range(3)]
    expected = {target_id: [] for target_id in targets}
    for index in range(13):
        target_id = targets[index % 2]
        run_id = store.create_run(target_id, ["iq"], {})
        store.update_run(run_id, status="done", summary={"overall_status": "pass"})
        expected[target_id].append(run_id)

    selected = targets[0]
    collected = []
    for page in range(1, 5):
        response = client.get("/api/runs", params={
            "target_id": selected, "page": page, "page_size": 2,
        })
        assert response.status_code == 200
        payload = response.json()
        assert payload["total"] == 7
        assert payload["pages"] == 4
        assert all(run["target_id"] == selected for run in payload["runs"])
        collected.extend(run["id"] for run in payload["runs"])
        assert "history-private-key" not in response.text
    assert collected == list(reversed(expected[selected]))

    store.update_target(selected, name="renamed", model="new-model",
                        base_url="https://new.example/v1", api_key="updated-private-key")
    assert client.get("/api/runs", params={"target_id": selected}).json()["runs"][0]["id"] == collected[0]
    store.delete_target(selected)
    deleted = client.get("/api/runs", params={
        "target_id": selected, "page": 999, "page_size": 2,
    }).json()
    assert deleted["total"] == 7 and deleted["page"] == 4
    detail = client.get(f"/api/runs/{collected[0]}").json()
    assert detail["target"] is None
    assert detail["run"]["target_id"] == selected
    for target_id in (targets[2], 999999):
        empty = client.get("/api/runs", params={
            "target_id": target_id, "page": 2, "page_size": 2,
        }).json()
        assert empty["runs"] == []
        assert empty["total"] == 0 and empty["page"] == empty["pages"] == 1
    other = client.get("/api/runs", params={"target_id": targets[1]}).json()["runs"]
    assert [run["id"] for run in other] == list(reversed(expected[targets[1]]))


def test_targets_filter_before_slice_and_facets_remain_full(api):
    client, store, _, _ = _seed(api)
    for index in range(5):
        store.add_target(
            name=f"alpha-{index}" if index < 3 else f"other-{index}",
            base_url="https://upstream.example/v1", model="m",
            api_key=f"key-{index}", enabled=index != 1,
            extra={"account_type": "apikey" if index < 3 else "oauth",
                   "source": "panel_sync" if index < 3 else "manual"},
        )

    response = client.get("/api/targets", params={"q": "alpha", "page_size": 2})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 3
    assert body["enabled_count"] == 2
    assert body["pages"] == 2
    assert len(body["targets"]) == 2
    assert set(body["facets"]["account_types"]) == {"apikey", "oauth", "unknown"}

    empty = client.get("/api/targets", params={"q": "missing", "page_size": 2})
    assert empty.status_code == 200
    assert empty.json()["targets"] == []
    assert empty.json()["total"] == 0
    assert empty.json()["pages"] == 1

    last = client.get("/api/targets", params={"q": "alpha", "page": 99, "page_size": 2})
    assert last.status_code == 200
    assert last.json()["page"] == 2
    assert len(last.json()["targets"]) == 1

    # The no-page call continues to return the complete filtered collection.
    legacy = client.get("/api/targets", params={"q": "alpha"}).json()
    assert len(legacy["targets"]) == 3
    assert "page" not in legacy


def test_findings_and_probes_are_sql_paged_and_exports_are_complete(api):
    client, store, target_id, run_id = _seed(api)
    _seed_large_records(store, run_id, target_id)

    warn_total = 1002  # even indexes are info; odd indexes are warn
    finding_page = client.get("/api/findings", params={
        "run_id": run_id, "severity": "warn", "page_size": 100,
    })
    assert finding_page.status_code == 200, finding_page.text
    finding_body = finding_page.json()
    assert finding_body["total"] == warn_total
    assert finding_body["pages"] == 11

    default_finding_page = client.get(f"/api/runs/{run_id}/findings")
    assert default_finding_page.status_code == 200
    assert default_finding_page.json()["page_size"] == 20
    assert len(default_finding_page.json()["findings"]) == 20
    finding_ids = []
    for page in range(1, finding_body["pages"] + 1):
        response = client.get("/api/findings", params={
            "run_id": run_id, "severity": "warn", "page": page, "page_size": 100,
        })
        assert response.status_code == 200
        finding_ids.extend(row["id"] for row in response.json()["findings"])
    assert len(finding_ids) == warn_total
    assert len(set(finding_ids)) == warn_total

    probe_page = client.get(f"/api/runs/{run_id}/probes",
                            params={"page_size": 100})
    assert probe_page.status_code == 200, probe_page.text
    probe_body = probe_page.json()
    assert probe_body["total"] == 5005
    assert probe_body["pages"] == 51
    default_probe_page = client.get(f"/api/runs/{run_id}/probes")
    assert default_probe_page.status_code == 200
    assert default_probe_page.json()["page_size"] == 20
    assert len(default_probe_page.json()["probes"]) == 20
    probe_ids = []
    for page in range(1, probe_body["pages"] + 1):
        response = client.get(f"/api/runs/{run_id}/probes",
                              params={"page": page, "page_size": 100})
        assert response.status_code == 200
        probe_ids.extend(row["id"] for row in response.json()["probes"])
    assert len(probe_ids) == 5005
    assert len(set(probe_ids)) == 5005
    assert probe_ids == sorted(probe_ids)

    finding_endpoint = client.get(f"/api/runs/{run_id}/findings",
                                  params={"page": 999, "page_size": 100})
    assert finding_endpoint.status_code == 200
    assert finding_endpoint.json()["page"] == 21
    assert client.get("/api/runs/999999/findings", params={"page": 1}).status_code == 404
    assert client.get("/api/runs/999999/probes", params={"page": 1}).status_code == 404

    compact = client.get(f"/api/runs/{run_id}",
                         params={"include_records": "false"})
    assert compact.status_code == 200, compact.text
    compact_body = compact.json()
    assert compact_body["findings"] == []
    assert compact_body["probes"] == []
    assert compact_body["findings_total"] == 2005
    assert compact_body["probes_total"] == 5005
    assert len(compact_body["results"]) == 1
    assert compact_body["run"]["summary"]["conclusion"]

    export = client.get(f"/api/runs/{run_id}/export")
    assert export.status_code == 200
    exported = json.loads(export.text)
    assert len(exported["findings"]) == 2005
    assert len(exported["probes"]) == 5005
    assert "private-finding-1" not in export.text
    assert "private-probe-1" not in export.text

    legacy = client.get("/api/findings", params={"run_id": run_id, "limit": 2})
    assert legacy.status_code == 200
    assert len(legacy.json()["findings"]) == 2
    assert "page" not in legacy.json()

    for path in (f"/api/runs/{run_id}/findings", f"/api/runs/{run_id}/probes"):
        assert client.get(path, params={"page": 0}).status_code == 422
        assert client.get(path, params={"page_size": 101}).status_code == 422


def test_registry_and_accounts_can_be_sliced_without_leaking_keys(api, monkeypatch):
    client, store, module = api
    instance_id = store.upsert_instance("fake", "https://panel.example", meta={})
    for index in range(3):
        store.upsert_channel(instance_id, str(index), name=f"channel-{index}")

    class FakeAdapter:
        kind = "fake"
        compliance_required = False
        pg_used = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def upstream_accounts(self):
            return [
                {"id": str(index), "name": f"account-{index}", "platform": "openai",
                 "credentials": {"base_url": "https://api.example",
                                  "api_key": f"account-secret-{index}"}}
                for index in range(3)
            ]

    monkeypatch.setattr(module, "_adapter_for_instance",
                        lambda instance, payload=None: FakeAdapter())

    instances = client.get("/api/instances", params={"page_size": 1}).json()
    assert instances["total"] == 1
    assert instances["pages"] == 1

    channels = client.get(f"/api/instances/{instance_id}/channels",
                          params={"page_size": 1}).json()
    assert channels["total"] == 3
    assert len(channels["channels"]) == 1

    for method, kwargs in (("get", {}), ("post", {"json": {}})):
        response = getattr(client, method)(
            f"/api/instances/{instance_id}/accounts",
            params={"page_size": 1}, **kwargs)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 3
        assert body["pages"] == 3
        assert len(body["accounts"]) == 1
        assert "account-secret" not in response.text
        assert "api_key_masked" in body["accounts"][0]

    for path, key in (("/api/checks", "checks"), ("/api/banks", "banks")):
        response = client.get(path, params={"page_size": 1})
        assert response.status_code == 200, response.text
        body = response.json()
        assert key in body
        assert body["page_size"] == 1
        assert body["pages"] >= 1
        assert len(body[key]) <= 1

    for path in ("/api/instances", f"/api/instances/{instance_id}/channels",
                 "/api/checks", "/api/banks"):
        assert client.get(path, params={"page_size": 0}).status_code == 422
