"""SQLite artifact persistence and retired-finding compatibility tests."""
from __future__ import annotations

import asyncio
import hashlib

import pytest

from aichecker.checks.base import CheckContext
from aichecker.checks.pelican import PelicanCheck
from aichecker.config import Config
from aichecker.models import ProbeResponse, TargetSpec
from aichecker.store import MAX_ARTIFACT_BYTES, Store


@pytest.fixture()
def store(tmp_path):
    cfg = Config({"storage": {"db_path": str(tmp_path / "artifacts.db")}})
    return Store(cfg)


def _new_run(store):
    target = store.add_target(name="offline-pelican", model="fake-model")
    return store.create_run(target, ["pelican"], {})


@pytest.mark.parametrize("content", [
    '\ufeff<!DOCTYPE html>\r\n<html><body><svg><text>鹈鹕 &amp; 自行车</text></svg></body></html>\r\n',
    '```html\n<html><body>Partial response: Bearer sk-do-not-redact\n```',
    '{"error":"exact JSON response, not an object to decode"}',
    '["original", "JSON", "array"]',
    ' \r\n\t ',
    'invalid HTML with a NUL: \x00 and Unicode: 鹈鹕',
])
def test_artifact_roundtrip_preserves_original_text_and_metadata(store, content):
    run_id = _new_run(store)
    artifact_id = store.add_artifact(run_id, "pelican", content)
    assert isinstance(artifact_id, int) and artifact_id > 0
    artifact = store.get_artifact(run_id, "pelican", artifact_id)
    assert artifact == {
        "id": artifact_id, "run_id": run_id, "check_id": "pelican",
        "content_type": "text/html; charset=utf-8", "content": content,
        "bytes": len(content.encode("utf-8")),
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "created_at": artifact["created_at"],
    }
    assert artifact["created_at"] > 0
    assert isinstance(artifact["content"], str)
    assert store.list_results(run_id) == []
    assert store.list_probe_records(run_id) == []
    assert store.count_findings(run_id) == 0


def test_artifact_get_requires_matching_run_check_and_id(store):
    first_run, second_run = _new_run(store), _new_run(store)
    first_id = store.add_artifact(first_run, "pelican", "first")
    second_id = store.add_artifact(second_run, "pelican", "second")
    third_id = store.add_artifact(first_run, "other", "third")
    assert store.get_artifact(first_run, "pelican", first_id)["content"] == "first"
    assert store.get_artifact(second_run, "pelican", second_id)["content"] == "second"
    assert store.get_artifact(first_run, "other", third_id)["content"] == "third"
    assert store.get_artifact(second_run, "pelican", first_id) is None
    assert store.get_artifact(first_run, "other", first_id) is None
    assert store.get_artifact(first_run, "pelican", second_id) is None
    assert store.get_artifact(first_run, "pelican", 999999) is None


def test_artifact_cap_counts_utf8_bytes_not_characters_and_never_truncates(store):
    run_id = _new_run(store)
    content = "鹈" * (MAX_ARTIFACT_BYTES // 3) + "x"
    assert len(content.encode("utf-8")) == MAX_ARTIFACT_BYTES
    artifact_id = store.add_artifact(run_id, "pelican", content)
    assert store.get_artifact(run_id, "pelican", artifact_id)["content"] == content
    with pytest.raises(ValueError, match="UTF-8 bytes"):
        store.add_artifact(run_id, "pelican", content + "x")
    with pytest.raises(ValueError, match="UTF-8 bytes"):
        store.add_artifact(run_id, "pelican", "鹈" * (MAX_ARTIFACT_BYTES // 3 + 1))
    assert store.query_one("SELECT COUNT(*) AS total FROM artifacts")["total"] == 1


@pytest.mark.parametrize("run_id,check_id,content,error", [
    (0, "pelican", "x", ValueError),
    (-1, "pelican", "x", ValueError),
    (True, "pelican", "x", ValueError),
    (None, "pelican", "x", ValueError),
    (1, "", "x", ValueError),
    (1, " ", "x", ValueError),
    (1, "pelican", "", ValueError),
    (1, "pelican", b"html", TypeError),
])
def test_artifact_rejects_unscoped_empty_or_nontext_inputs(store, run_id, check_id, content, error):
    with pytest.raises(error):
        store.add_artifact(run_id, check_id, content)
    assert store.query_one("SELECT COUNT(*) AS total FROM artifacts")["total"] == 0


def test_artifact_schema_is_additive_idempotent_and_preserves_old_records(store):
    run_id = _new_run(store)
    result_id = store.add_result(run_id, "cache", "Cache", "warn", None, 0.0,
                                 "old result", {"old": True}, 1)
    finding_id = store.add_finding(run_id, None, None, "billing", "info", "billing",
                                    "old billing", "history remains", {})
    with store.conn() as con:
        con.execute("DROP TABLE artifacts")
    reopened = Store(store.cfg)
    reopened_again = Store(store.cfg)
    assert reopened.list_results(run_id)[0]["id"] == result_id
    assert reopened.get_run(run_id)["id"] == run_id
    assert reopened.list_findings(run_id, include_retired=True)[0]["id"] == finding_id
    artifact_id = reopened.add_artifact(run_id, "pelican", "original")
    assert reopened_again.get_artifact(run_id, "pelican", artifact_id)["content"] == "original"
    indexes = reopened.query("PRAGMA index_list(artifacts)")
    assert any(row["name"] == "idx_artifacts_scope" for row in indexes)


def test_artifact_get_and_add_self_heal_missing_schema(store):
    with store.conn() as con:
        con.execute("DROP TABLE artifacts")
    assert store.get_artifact(1, "pelican", 1) is None
    with store.conn() as con:
        con.execute("DROP TABLE artifacts")
    artifact_id = store.add_artifact(1, "pelican", "saved after initialization")
    assert store.get_artifact(1, "pelican", artifact_id)["content"] == "saved after initialization"


def test_artifact_persistence_errors_propagate(store, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no space")
    monkeypatch.setattr(store, "execute", fail)
    with pytest.raises(OSError, match="no space"):
        store.add_artifact(1, "pelican", "original")


def test_retired_billing_filter_applies_before_limit_offset_and_count(store):
    first_run, second_run = _new_run(store), _new_run(store)
    visible_ids = []
    for check_id, severity in [
        ("cache", "warn"), ("token_audit", "warn"), ("Billing", "warn"),
        ("billing_extra", "info"), ("", "info"),
    ]:
        visible_ids.append(store.add_finding(
            first_run, None, None, check_id, severity, "billing", check_id, "", {},
        ))
    other_id = store.add_finding(second_run, None, None, "cache", "warn", "billing", "other run", "", {})
    # Newer retired rows would fill the requested page if filtering happened
    # after LIMIT. A shared billing category must remain visible.
    retired_ids = [store.add_finding(
        first_run, None, None, "billing", "warn", "billing", "retired", "", {},
    ) for _ in range(8)]
    expected = list(reversed(visible_ids))
    assert [row["id"] for row in store.list_findings(first_run, limit=2)] == expected[:2]
    assert [row["id"] for row in store.list_findings(first_run, limit=2, offset=2)] == expected[2:4]
    assert [row["id"] for row in store.list_findings(first_run, limit=None, offset=2)] == expected[2:]
    assert store.count_findings(first_run) == 5
    assert store.count_findings(first_run, severity="warn") == 3
    assert [row["id"] for row in store.list_findings(first_run, severity="warn")] == visible_ids[2::-1]
    assert store.count_findings() == 6
    assert store.list_findings(limit=1)[0]["id"] == other_id
    assert store.count_findings(first_run, include_retired=True) == 13
    assert store.count_findings(first_run, severity="warn", include_retired=True) == 11
    assert store.list_findings(first_run, limit=2, include_retired=True)[0]["id"] == retired_ids[-1]
    assert store.query_one("SELECT COUNT(*) AS total FROM findings")["total"] == 14


def test_legacy_null_check_id_is_not_removed_with_billing(store):
    run_id = _new_run(store)
    store.execute("INSERT INTO findings(run_id, check_id, category) VALUES(?, NULL, 'billing')", (run_id,))
    assert store.count_findings(run_id) == 1
    assert store.list_findings(run_id)[0]["check_id"] is None


@pytest.mark.parametrize("text,ok", [
    ('<!doctype html><html><body><svg><text>鹈鹕</text></svg></body></html>', True),
    ('```html\n<html><body><svg>\n```', True),
    ('{"error":"Bearer sk-preserve-original"}', False),
])
def test_check_saves_real_sqlite_artifact_for_success_and_failure(store, text, ok):
    run_id = _new_run(store)

    class OfflineClient:
        async def chat(self, req, recorder=None):
            return ProbeResponse(ok=ok, text=text, stream_complete=ok,
                                 error=None if ok else "upstream interrupted")

    cfg = Config({"checks": {}, "engine": {"retries": 0}})
    ctx = CheckContext(TargetSpec(model="fake-model"), OfflineClient(), cfg,
                       store=store, run_id=run_id)
    result = asyncio.run(PelicanCheck().run(ctx))
    metadata = result.metrics["artifact"]
    assert metadata["available"] is True
    artifact = store.get_artifact(run_id, "pelican", metadata["id"])
    assert artifact["content"] == text
    assert artifact["bytes"] == metadata["bytes"]
    assert artifact["sha256"] == metadata["sha256"]
    assert result.score is None
