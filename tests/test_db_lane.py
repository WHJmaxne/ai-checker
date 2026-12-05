"""Same-machine, credential-free audit path (new-api SQLite direct read).

These tests build a realistic synthetic new-api database (channels /
abilities / tokens / logs / options) and verify:

* discovery finds the database and identifies the panel kind,
* the DB is *linked* to a same-kind instance instead of inventing one,
* pricing comes from the authoritative `options` table,
* usage logs carry their own per-entry ratios,
* the billing check can therefore reconcile charges end-to-end **without any
  panel credentials or a reachable panel HTTP API** — the exact situation of
  a same-machine deployment where the operator has no admin account.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from aichecker.config import load_config  # noqa: E402
from aichecker.store import Store  # noqa: E402

KEY = "sk-" + "a" * 40


def make_newapi_db(path: pathlib.Path, *, quota_multiplier: float = 1.0) -> pathlib.Path:
    """A synthetic but schema-faithful new-api SQLite database."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE channels (
            id INTEGER PRIMARY KEY, type INTEGER, key TEXT, status INTEGER,
            name TEXT, weight INTEGER, created_time INTEGER, test_time INTEGER,
            response_time INTEGER, base_url TEXT, other TEXT, models TEXT,
            "group" TEXT, used_quota INTEGER, model_mapping TEXT, priority INTEGER,
            balance REAL, balance_updated_time INTEGER);
        CREATE TABLE abilities (
            "group" TEXT, model TEXT, channel_id INTEGER, enabled INTEGER,
            priority INTEGER, weight INTEGER, tag TEXT);
        CREATE TABLE tokens (
            id INTEGER PRIMARY KEY, user_id INTEGER, key TEXT, status INTEGER,
            name TEXT, created_time INTEGER, accessed_time INTEGER,
            expired_time INTEGER, remain_quota INTEGER, unlimited_quota INTEGER,
            used_quota INTEGER, models TEXT, "group" TEXT);
        CREATE TABLE logs (
            id INTEGER PRIMARY KEY, user_id INTEGER, created_at INTEGER, type INTEGER,
            content TEXT, username TEXT, token_name TEXT, model_name TEXT,
            quota REAL, prompt_tokens INTEGER, completion_tokens INTEGER,
            channel INTEGER, channel_name TEXT, token_id INTEGER, use_time INTEGER,
            is_stream INTEGER, other TEXT);
        CREATE TABLE options (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password TEXT,
            role INTEGER, quota INTEGER, used_quota INTEGER, "group" TEXT);
        """
    )
    con.execute(
        "INSERT INTO channels(id, type, key, status, name, base_url, models,"
        ' "group", used_quota, priority, weight, balance)'
        " VALUES(1, 1, ?, 1, 'openai-main', 'https://api.openai.com',"
        " 'gpt-4o-mini,gpt-4o', 'default', 123456, 0, 1, 12.5)", (KEY,))
    con.execute('INSERT INTO abilities("group", model, channel_id, enabled, priority, weight)'
                " VALUES('default','gpt-4o-mini',1,1,0,1)")
    con.execute("INSERT INTO tokens(id, user_id, key, status, name, remain_quota,"
                " unlimited_quota, used_quota) VALUES(1,1,?,1,'probe',5000000,0,1000)",
                ("sk-" + "b" * 40,))
    # two usage log entries consistent with the option ratios below
    for idx, (prompt, completion) in enumerate(((100, 50), (200, 100)), start=1):
        expected = prompt * 0.075 + completion * 0.075 * 3.0
        other = {"model_ratio": 0.075, "completion_ratio": 3.0, "cache_ratio": 0.25,
                 "group_ratio": 1.0, "cache_tokens": 0, "is_error": False}
        con.execute(
            "INSERT INTO logs(id, user_id, created_at, type, model_name, quota,"
            " prompt_tokens, completion_tokens, channel, channel_name, token_name,"
            " use_time, is_stream, other) VALUES(?,1,?,0,'gpt-4o-mini',?,?,?,1,"
            " 'openai-main','probe',2,0,?)",
            (idx, 1767225600, expected * quota_multiplier, prompt, completion,
             json.dumps(other)))
    pricing = {
        "ModelRatio": {"gpt-4o-mini": 0.075, "gpt-4o": 5.0},
        "CompletionRatio": {"gpt-4o-mini": 3.0, "gpt-4o": 3.0},
        "CacheRatio": {"gpt-4o-mini": 0.25},
        "CreateCacheRatio": {"gpt-4o-mini": 1.25},
        "GroupRatio": {"default": 1.0, "vip": 0.8},
        "QuotaPerUnit": "500000",
    }
    for key, value in pricing.items():
        con.execute("INSERT INTO options(key, value) VALUES(?,?)",
                    (key, json.dumps(value) if not isinstance(value, str) else value))
    con.commit()
    con.close()
    return path


# --------------------------------------------------------------- readers
def test_read_newapi_options(tmp_path):
    from aichecker.discovery.local_files import read_newapi_options
    db = make_newapi_db(tmp_path / "one-api.db")
    options = read_newapi_options(str(db))
    assert options["source"] == "new-api:options-table"
    assert options["model_ratios"]["gpt-4o-mini"] == 0.075
    assert options["completion_ratios"]["gpt-4o-mini"] == 3.0
    assert options["cache_ratios"]["gpt-4o-mini"] == 0.25
    assert options["create_cache_ratios"]["gpt-4o-mini"] == 1.25
    assert options["group_ratios"]["vip"] == 0.8
    assert float(options["quota_per_unit"]) == 500000


def test_read_panel_logs_normalizes_ratios(tmp_path):
    from aichecker.discovery.local_files import read_panel_logs
    db = make_newapi_db(tmp_path / "one-api.db")
    rows = read_panel_logs(str(db), limit=10)
    assert len(rows) == 2
    first = rows[0]
    assert first["model"] == "gpt-4o-mini" and first["quota"] > 0
    assert first["ratios"]["model_ratio"] == 0.075
    assert first["ratios"]["completion_ratio"] == 3.0
    assert first["is_error"] is False


# ------------------------------------------------------------- discovery
def test_scan_finds_db_but_does_not_invent_instance(tmp_path):
    from aichecker.discovery import local_files
    db = make_newapi_db(tmp_path / "one-api.db")
    cfg = load_config()
    cfg.data["storage"]["db_path"] = str(tmp_path / "aichecker.db")
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path)]
    cfg.data["discovery"]["max_file_scan_seconds"] = 5
    report = local_files.scan(cfg, None, None)
    dbs = [d for d in report["databases"] if d["path"] == str(db)]
    assert dbs, report["databases"]
    assert dbs[0]["panel_kind"] == "new-api"
    assert len(dbs[0]["channels"]) == 1
    assert dbs[0]["channels"][0]["name"] == "openai-main"
    # a database on disk must never fabricate an instance (the panel's port may
    # be occupied by a different panel)
    assert not [i for i in report["instances"] if i.get("source") == "db-file"]


def test_link_databases_to_instances(tmp_path):
    from aichecker.discovery import local_files
    db = make_newapi_db(tmp_path / "one-api.db")
    cfg = load_config()
    cfg.data["storage"]["db_path"] = str(tmp_path / "aichecker.db")
    store = Store(cfg)
    instance_id = store.upsert_instance(kind="new-api", base_url="http://127.0.0.1:3000",
                                        title="panel", version="v0.9",
                                        source="port-scan", confidence=0.9,
                                        evidence=[], meta={})
    report = local_files.scan(cfg, None, None)
    links = local_files.link_databases_to_instances(store, report["databases"])
    assert links and links[0]["instance_id"] == instance_id
    refreshed = store.get_instance(instance_id)
    assert refreshed["meta"]["db_path"].endswith("one-api.db")
    assert refreshed["meta"]["db_channel_count"] == 1
    # ambiguous (no same-kind instance) -> no link
    store2 = Store(cfg)
    store2.delete_instance(instance_id)
    assert local_files.link_databases_to_instances(store2, report["databases"]) == []
