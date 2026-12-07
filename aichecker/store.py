"""SQLite persistence layer (stdlib sqlite3, WAL, per-call connections).

Holds discovered instances/channels, test targets, runs, per-check results,
findings, per-request probe records (for billing reconciliation) and
reference profiles.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from .config import Config, load_config

MAX_ARTIFACT_BYTES = 1024 * 1024

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'unknown',
    base_url TEXT NOT NULL,
    title TEXT DEFAULT '',
    version TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    confidence REAL DEFAULT 0,
    evidence TEXT DEFAULT '[]',
    meta TEXT DEFAULT '{}',
    created_at REAL,
    updated_at REAL,
    UNIQUE(kind, base_url)
);

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id INTEGER NOT NULL,
    remote_id TEXT DEFAULT '',
    name TEXT DEFAULT '',
    kind TEXT DEFAULT '',
    models TEXT DEFAULT '[]',
    group_name TEXT DEFAULT '',
    status TEXT DEFAULT '',
    base_url TEXT DEFAULT '',
    credential_masked TEXT DEFAULT '',
    credential_ref TEXT DEFAULT '{}',
    raw TEXT DEFAULT '{}',
    discovered_at REAL,
    UNIQUE(instance_id, remote_id)
);

CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id INTEGER,
    channel_id INTEGER,
    name TEXT DEFAULT '',
    protocol TEXT DEFAULT 'openai_chat',
    base_url TEXT DEFAULT '',
    api_key TEXT DEFAULT '',
    model TEXT DEFAULT '',
    headers TEXT DEFAULT '{}',
    declared_model TEXT DEFAULT '',
    declared_family TEXT DEFAULT '',
    declared_tier TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    extra TEXT DEFAULT '{}',
    created_at REAL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER,
    suite TEXT DEFAULT '[]',
    status TEXT DEFAULT 'queued',
    progress REAL DEFAULT 0,
    started_at REAL,
    finished_at REAL,
    config TEXT DEFAULT '{}',
    summary TEXT DEFAULT '{}',
    error TEXT,
    requests_used INTEGER DEFAULT 0,
    tokens_used INTEGER DEFAULT 0,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    check_id TEXT NOT NULL,
    title TEXT DEFAULT '',
    status TEXT DEFAULT 'inconclusive',
    score REAL,
    confidence REAL,
    summary TEXT DEFAULT '',
    metrics TEXT DEFAULT '{}',
    evidence TEXT DEFAULT '{}',
    duration_ms INTEGER DEFAULT 0,
    requests_used INTEGER DEFAULT 0,
    tokens_used INTEGER DEFAULT 0,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    check_id TEXT NOT NULL,
    content_type TEXT NOT NULL,
    content TEXT NOT NULL,
    bytes INTEGER NOT NULL CHECK(bytes BETWEEN 1 AND 1048576),
    sha256 TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    target_id INTEGER,
    instance_id INTEGER,
    check_id TEXT DEFAULT '',
    severity TEXT DEFAULT 'info',
    category TEXT DEFAULT '',
    title TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    evidence TEXT DEFAULT '{}',
    created_at REAL
);

CREATE TABLE IF NOT EXISTS probe_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    target_id INTEGER,
    probe_id TEXT DEFAULT '',
    protocol TEXT DEFAULT '',
    model TEXT DEFAULT '',
    endpoint TEXT DEFAULT '',
    purpose TEXT DEFAULT '',
    http_status INTEGER,
    ok INTEGER DEFAULT 0,
    error TEXT,
    reported_prompt INTEGER,
    reported_completion INTEGER,
    reported_total INTEGER,
    reported_cached INTEGER,
    reported_cache_creation INTEGER,
    reported_cache_read INTEGER,
    local_prompt_tokens INTEGER,
    local_completion_tokens INTEGER,
    latency_ms INTEGER,
    ttft_ms INTEGER,
    payload TEXT DEFAULT '{}',
    response_excerpt TEXT DEFAULT '',
    created_at REAL
);

CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT DEFAULT '',
    family TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'builtin',
    target_id INTEGER,
    version TEXT DEFAULT '',
    data TEXT DEFAULT '{}',
    created_at REAL,
    UNIQUE(model, source, target_id)
);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_ids TEXT DEFAULT '[]',
    suite TEXT DEFAULT '[]',
    interval_minutes INTEGER DEFAULT 60,
    enabled INTEGER DEFAULT 1,
    last_run_at REAL,
    next_run_at REAL,
    created_at REAL
);

CREATE INDEX IF NOT EXISTS idx_results_run ON results(run_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_scope ON artifacts(run_id, check_id, id);
CREATE INDEX IF NOT EXISTS idx_findings_run ON findings(run_id);
CREATE INDEX IF NOT EXISTS idx_probe_run ON probe_records(run_id);
CREATE INDEX IF NOT EXISTS idx_runs_target ON runs(target_id);
"""


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class Store:
    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or load_config()
        self.path = pathlib.Path(self.cfg.db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    # -- low level ------------------------------------------------------
    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def _init(self) -> None:
        with self.conn() as con:
            con.executescript(SCHEMA)

    # -- generic helpers ------------------------------------------------
    @staticmethod
    def _rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
        out = []
        for row in rows:
            item = dict(row)
            for key, value in list(item.items()):
                if isinstance(value, str) and value[:1] in "[{":
                    try:
                        item[key] = json.loads(value)
                    except Exception:
                        pass
            out.append(item)
        return out

    def _reinit_if_missing_schema(self, exc: Exception) -> bool:
        """Self-heal when the database file disappeared/emptied at runtime.

        Happens in practice when a user (or a cleanup script, or antivirus)
        removes the file while the service is running; without this the server
        would answer 500 on every request until a restart.
        """
        if isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc):
            try:
                self._init()
                return True
            except Exception:
                return False
        return False

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        try:
            with self.conn() as con:
                return self._rows(con.execute(sql, params).fetchall())
        except sqlite3.OperationalError as exc:
            if self._reinit_if_missing_schema(exc):
                with self.conn() as con:
                    return self._rows(con.execute(sql, params).fetchall())
            raise

    def query_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple = ()) -> int:
        try:
            with self.conn() as con:
                cur = con.execute(sql, params)
                return cur.lastrowid or 0
        except sqlite3.OperationalError as exc:
            if self._reinit_if_missing_schema(exc):
                with self.conn() as con:
                    cur = con.execute(sql, params)
                    return cur.lastrowid or 0
            raise

    # -- instances ------------------------------------------------------
    def upsert_instance(self, kind: str, base_url: str, **fields: Any) -> int:
        """Insert or MERGE an instance.

        Several discovery lanes may see the same panel (port scan finds the
        HTTP surface, the config-file lane finds the DSN, a later scan finds
        the version).  Merging keeps the strongest evidence rather than letting
        the last writer clobber it: confidence is the maximum, meta is merged
        per key (new keys win), evidence lists are concatenated (deduped by
        probe+detail), and source/title/version prefer the non-empty or
        higher-confidence value.
        """
        now = time.time()
        existing = self.query_one(
            "SELECT * FROM instances WHERE kind=? AND base_url=?", (kind, base_url)
        )
        incoming_conf = float(fields.get("confidence", 0.0) or 0.0)
        incoming_meta = fields.get("meta") if isinstance(fields.get("meta"), dict) else {}
        incoming_evidence = fields.get("evidence") if isinstance(fields.get("evidence"), list) else []
        if existing:
            prev_conf = float(existing.get("confidence") or 0.0)
            prev_meta = existing.get("meta") if isinstance(existing.get("meta"), dict) else {}
            prev_evidence = existing.get("evidence") if isinstance(existing.get("evidence"), list) else []
            merged_meta = {**prev_meta, **incoming_meta}
            seen = {(e.get("probe"), e.get("detail")) for e in prev_evidence
                    if isinstance(e, dict)}
            merged_evidence = list(prev_evidence)
            for item in incoming_evidence:
                if not isinstance(item, dict):
                    continue
                key = (item.get("probe"), item.get("detail"))
                if key not in seen:
                    merged_evidence.append(item)
                    seen.add(key)
            strongest = (existing.get("source") or "manual") if prev_conf >= incoming_conf                 else fields.get("source", "manual")
            cols = {
                "title": fields.get("title") or existing.get("title") or "",
                "version": fields.get("version") or existing.get("version") or "",
                "source": strongest,
                "confidence": max(prev_conf, incoming_conf),
                "evidence": _json_dumps(merged_evidence),
                "meta": _json_dumps(merged_meta),
            }
        else:
            cols = {
                "title": fields.get("title", ""),
                "version": fields.get("version", ""),
                "source": fields.get("source", "manual"),
                "confidence": incoming_conf,
                "evidence": _json_dumps(incoming_evidence),
                "meta": _json_dumps(incoming_meta),
            }
        if existing:
            sets = ", ".join(f"{k}=?" for k in cols)
            self.execute(
                f"UPDATE instances SET {sets}, updated_at=? WHERE id=?",
                (*cols.values(), now, existing["id"]),
            )
            return int(existing["id"])
        return self.execute(
            "INSERT INTO instances(kind, base_url, title, version, source, confidence,"
            " evidence, meta, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                kind,
                base_url,
                cols["title"],
                cols["version"],
                cols["source"],
                cols["confidence"],
                cols["evidence"],
                cols["meta"],
                now,
                now,
            ),
        )

    def list_instances(self, limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
        sql = (
            "SELECT i.*, (SELECT COUNT(*) FROM channels c WHERE c.instance_id=i.id)"
            " AS channel_count FROM instances i ORDER BY i.updated_at DESC, i.id DESC"
        )
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.query(sql, tuple(params))

    def count_instances(self) -> int:
        row = self.query_one("SELECT COUNT(*) AS total FROM instances")
        return int((row or {}).get("total") or 0)

    def get_instance(self, instance_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM instances WHERE id=?", (instance_id,))

    def delete_instance(self, instance_id: int) -> None:
        self.execute("DELETE FROM channels WHERE instance_id=?", (instance_id,))
        self.execute("DELETE FROM instances WHERE id=?", (instance_id,))

    # -- channels -------------------------------------------------------
    def upsert_channel(self, instance_id: int, remote_id: str, **fields: Any) -> int:
        existing = self.query_one(
            "SELECT id FROM channels WHERE instance_id=? AND remote_id=?",
            (instance_id, remote_id),
        )
        cols = {
            "name": fields.get("name", ""),
            "kind": fields.get("kind", ""),
            "models": _json_dumps(fields.get("models", [])),
            "group_name": fields.get("group_name", ""),
            "status": str(fields.get("status", "")),
            "base_url": fields.get("base_url", ""),
            "credential_masked": fields.get("credential_masked", ""),
            "credential_ref": _json_dumps(fields.get("credential_ref", {})),
            "raw": _json_dumps(fields.get("raw", {})),
        }
        now = time.time()
        if existing:
            sets = ", ".join(f"{k}=?" for k in cols)
            self.execute(
                f"UPDATE channels SET {sets}, discovered_at=? WHERE id=?",
                (*cols.values(), now, existing["id"]),
            )
            return int(existing["id"])
        return self.execute(
            "INSERT INTO channels(instance_id, remote_id, name, kind, models, group_name,"
            " status, base_url, credential_masked, credential_ref, raw, discovered_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                instance_id,
                remote_id,
                cols["name"],
                cols["kind"],
                cols["models"],
                cols["group_name"],
                cols["status"],
                cols["base_url"],
                cols["credential_masked"],
                cols["credential_ref"],
                cols["raw"],
                now,
            ),
        )

    def list_channels(self, instance_id: int | None = None,
                      limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
        if instance_id is not None:
            sql = "SELECT * FROM channels WHERE instance_id=? ORDER BY id"
            params: list[Any] = [instance_id]
        else:
            sql = "SELECT * FROM channels ORDER BY id"
            params = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.query(sql, tuple(params))

    def count_channels(self, instance_id: int | None = None) -> int:
        if instance_id is not None:
            row = self.query_one(
                "SELECT COUNT(*) AS total FROM channels WHERE instance_id=?",
                (instance_id,),
            )
        else:
            row = self.query_one("SELECT COUNT(*) AS total FROM channels")
        return int((row or {}).get("total") or 0)

    # -- targets --------------------------------------------------------
    def add_target(self, **fields: Any) -> int:
        return self.execute(
            "INSERT INTO targets(instance_id, channel_id, name, protocol, base_url,"
            " api_key, model, headers, declared_model, declared_family, declared_tier,"
            " enabled, extra, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                fields.get("instance_id"),
                fields.get("channel_id"),
                fields.get("name", ""),
                fields.get("protocol", "openai_chat"),
                fields.get("base_url", ""),
                fields.get("api_key", ""),
                fields.get("model", ""),
                _json_dumps(fields.get("headers", {})),
                fields.get("declared_model", ""),
                fields.get("declared_family", ""),
                fields.get("declared_tier", ""),
                1 if fields.get("enabled", True) else 0,
                _json_dumps(fields.get("extra", {})),
                time.time(),
            ),
        )

    def update_target(self, target_id: int, **fields: Any) -> None:
        allowed = {
            "name", "protocol", "base_url", "api_key", "model", "headers",
            "declared_model", "declared_family", "declared_tier", "enabled", "extra",
        }
        cols = {k: v for k, v in fields.items() if k in allowed}
        if not cols:
            return
        for key in ("headers", "extra"):
            if key in cols and not isinstance(cols[key], str):
                cols[key] = _json_dumps(cols[key])
        if "enabled" in cols:
            cols["enabled"] = 1 if cols["enabled"] else 0
        sets = ", ".join(f"{k}=?" for k in cols)
        self.execute(f"UPDATE targets SET {sets} WHERE id=?", (*cols.values(), target_id))

    def list_targets(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM targets"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY id"
        return self.query(sql)

    def get_target(self, target_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM targets WHERE id=?", (target_id,))

    def delete_target(self, target_id: int) -> None:
        self.execute("DELETE FROM targets WHERE id=?", (target_id,))

    # -- runs -----------------------------------------------------------
    def create_run(self, target_id: int, suite: list[str], config: dict[str, Any]) -> int:
        return self.execute(
            "INSERT INTO runs(target_id, suite, status, config, created_at)"
            " VALUES(?,?,?,?,?)",
            (target_id, _json_dumps(suite), "queued", _json_dumps(config), time.time()),
        )

    def update_run(self, run_id: int, **fields: Any) -> None:
        allowed = {
            "status", "progress", "started_at", "finished_at", "summary", "error",
            "requests_used", "tokens_used",
        }
        cols = {k: v for k, v in fields.items() if k in allowed}
        if not cols:
            return
        if "summary" in cols and not isinstance(cols["summary"], str):
            cols["summary"] = _json_dumps(cols["summary"])
        sets = ", ".join(f"{k}=?" for k in cols)
        self.execute(f"UPDATE runs SET {sets} WHERE id=?", (*cols.values(), run_id))

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM runs WHERE id=?", (run_id,))

    def list_runs(self, limit: int | None = 100, target_id: int | None = None,
                  offset: int = 0) -> list[dict[str, Any]]:
        if target_id is not None:
            sql = "SELECT * FROM runs WHERE target_id=? ORDER BY id DESC"
            params: list[Any] = [target_id]
        else:
            sql = "SELECT * FROM runs ORDER BY id DESC"
            params = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.query(sql, tuple(params))

    def count_runs(self, target_id: int | None = None) -> int:
        if target_id is not None:
            row = self.query_one(
                "SELECT COUNT(*) AS total FROM runs WHERE target_id=?", (target_id,)
            )
        else:
            row = self.query_one("SELECT COUNT(*) AS total FROM runs")
        return int((row or {}).get("total") or 0)

    # -- generated artifacts --------------------------------------------
    def add_artifact(self, run_id: int, check_id: str, content: str, *,
                     content_type: str = "text/html; charset=utf-8") -> int:
        """Store original, untrusted generated text without modifying it.

        Artifacts are intentionally separate from JSON metrics/evidence and
        generic redaction. Callers must never serve this text as active HTML
        on the application's origin. The byte cap rejects, never truncates.
        """
        if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
            raise ValueError("artifact run_id must be a positive integer")
        if not isinstance(check_id, str) or not check_id.strip():
            raise ValueError("artifact check_id must be nonempty")
        if not isinstance(content, str):
            raise TypeError("artifact content must be text")
        encoded = content.encode("utf-8")
        if not encoded or len(encoded) > MAX_ARTIFACT_BYTES:
            raise ValueError(f"artifact must contain 1..{MAX_ARTIFACT_BYTES} UTF-8 bytes")
        return self.execute(
            "INSERT INTO artifacts(run_id, check_id, content_type, content, bytes,"
            " sha256, created_at) VALUES(?,?,?,?,?,?,?)",
            (run_id, check_id, content_type, content, len(encoded),
             hashlib.sha256(encoded).hexdigest(), time.time()),
        )

    def get_artifact(self, run_id: int, check_id: str,
                     artifact_id: int) -> dict[str, Any] | None:
        """Read one artifact only when all scope keys match.

        Do not use ``query_one`` here: its convenience JSON decoding would
        alter an original response that happened to begin with ``[`` or ``{``.
        """
        sql = "SELECT * FROM artifacts WHERE run_id=? AND check_id=? AND id=?"
        params = (run_id, check_id, artifact_id)
        try:
            with self.conn() as con:
                row = con.execute(sql, params).fetchone()
        except sqlite3.OperationalError as exc:
            if not self._reinit_if_missing_schema(exc):
                raise
            with self.conn() as con:
                row = con.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    # -- results / findings ---------------------------------------------
    def add_result(self, run_id: int, check_id: str, title: str, status: str,
                   score: float | None, confidence: float, summary: str,
                   metrics: dict[str, Any], duration_ms: int, requests_used: int = 0,
                   tokens_used: int = 0) -> int:
        return self.execute(
            "INSERT INTO results(run_id, check_id, title, status, score, confidence,"
            " summary, metrics, evidence, duration_ms, requests_used, tokens_used, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, check_id, title, status, score, confidence, summary,
                _json_dumps(metrics), "{}", duration_ms, requests_used, tokens_used,
                time.time(),
            ),
        )

    def list_results(self, run_id: int) -> list[dict[str, Any]]:
        return self.query(
            "SELECT * FROM results WHERE run_id=? ORDER BY id", (run_id,)
        )

    def add_finding(self, run_id: int | None, target_id: int | None,
                    instance_id: int | None, check_id: str, severity: str,
                    category: str, title: str, detail: str,
                    evidence: dict[str, Any]) -> int:
        return self.execute(
            "INSERT INTO findings(run_id, target_id, instance_id, check_id, severity,"
            " category, title, detail, evidence, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, target_id, instance_id, check_id, severity, category,
                title, detail, _json_dumps(evidence), time.time(),
            ),
        )

    def list_findings(self, run_id: int | None = None, limit: int | None = 500,
                      severity: str | None = None, offset: int = 0, *,
                      include_retired: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM findings"
        params: list[Any] = []
        # Retire only this check, not the shared billing category. Filtering
        # belongs in SQL so page sizes and totals stay consistent.
        where = [] if include_retired else ["COALESCE(check_id, '') != 'billing'"]
        if run_id is not None:
            where.append("run_id=?")
            params.append(run_id)
        if severity:
            where.append("severity=?")
            params.append(severity)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        return self.query(sql, tuple(params))

    def count_findings(self, run_id: int | None = None,
                       severity: str | None = None, *,
                       include_retired: bool = False) -> int:
        sql = "SELECT COUNT(*) AS total FROM findings"
        params: list[Any] = []
        where = [] if include_retired else ["COALESCE(check_id, '') != 'billing'"]
        if run_id is not None:
            where.append("run_id=?")
            params.append(run_id)
        if severity:
            where.append("severity=?")
            params.append(severity)
        if where:
            sql += " WHERE " + " AND ".join(where)
        row = self.query_one(sql, tuple(params))
        return int((row or {}).get("total") or 0)

    # -- probe records ---------------------------------------------------
    def add_probe_record(self, **fields: Any) -> int:
        return self.execute(
            "INSERT INTO probe_records(run_id, target_id, probe_id, protocol, model,"
            " endpoint, purpose, http_status, ok, error, reported_prompt,"
            " reported_completion, reported_total, reported_cached,"
            " reported_cache_creation, reported_cache_read, local_prompt_tokens,"
            " local_completion_tokens, latency_ms, ttft_ms, payload,"
            " response_excerpt, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                fields.get("run_id"),
                fields.get("target_id"),
                fields.get("probe_id", ""),
                fields.get("protocol", ""),
                fields.get("model", ""),
                fields.get("endpoint", ""),
                fields.get("purpose", ""),
                fields.get("http_status"),
                1 if fields.get("ok") else 0,
                fields.get("error"),
                fields.get("reported_prompt"),
                fields.get("reported_completion"),
                fields.get("reported_total"),
                fields.get("reported_cached"),
                fields.get("reported_cache_creation"),
                fields.get("reported_cache_read"),
                fields.get("local_prompt_tokens"),
                fields.get("local_completion_tokens"),
                fields.get("latency_ms"),
                fields.get("ttft_ms"),
                _json_dumps(fields.get("payload", {})),
                (fields.get("response_excerpt") or "")[:8000],
                time.time(),
            ),
        )

    def list_probe_records(self, run_id: int, limit: int | None = 1000,
                           offset: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM probe_records WHERE run_id=? ORDER BY id"
        params: list[Any] = [run_id]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        return self.query(sql, tuple(params))

    def count_probe_records(self, run_id: int) -> int:
        row = self.query_one(
            "SELECT COUNT(*) AS total FROM probe_records WHERE run_id=?", (run_id,)
        )
        return int((row or {}).get("total") or 0)

    # -- profiles --------------------------------------------------------
    def upsert_profile(self, model: str, source: str, target_id: int | None,
                       family: str, version: str, data: dict[str, Any]) -> int:
        return self.execute(
            "INSERT INTO profiles(model, family, source, target_id, version, data, created_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(model, source, target_id) DO UPDATE SET"
            " family=excluded.family, version=excluded.version, data=excluded.data,"
            " created_at=excluded.created_at",
            (model, family, source, target_id, version, _json_dumps(data), time.time()),
        )

    def get_profiles(self, model: str | None = None,
                     limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM profiles"
        params: list[Any] = []
        if model:
            sql += " WHERE model=?"
            params.append(model)
        else:
            sql += " ORDER BY model, source, id"
        if model:
            sql += " ORDER BY source, id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.query(sql, tuple(params))

    def count_profiles(self, model: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS total FROM profiles"
        params: tuple[Any, ...] = ()
        if model:
            sql += " WHERE model=?"
            params = (model,)
        row = self.query_one(sql, params)
        return int((row or {}).get("total") or 0)

    # -- schedules -------------------------------------------------------
    def add_schedule(self, target_ids: list[int], suite: list[str],
                     interval_minutes: int) -> int:
        now = time.time()
        return self.execute(
            "INSERT INTO schedules(target_ids, suite, interval_minutes, enabled,"
            " next_run_at, created_at) VALUES(?,?,?,?,?,?)",
            (
                _json_dumps(target_ids), _json_dumps(suite), interval_minutes, 1,
                now + interval_minutes * 60, now,
            ),
        )

    def list_schedules(self, limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM schedules ORDER BY id"
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.query(sql, tuple(params))

    def count_schedules(self) -> int:
        row = self.query_one("SELECT COUNT(*) AS total FROM schedules")
        return int((row or {}).get("total") or 0)

    def update_schedule(self, schedule_id: int, **fields: Any) -> None:
        allowed = {"enabled", "last_run_at", "next_run_at", "interval_minutes", "suite", "target_ids"}
        cols = {k: v for k, v in fields.items() if k in allowed}
        if not cols:
            return
        for key in ("suite", "target_ids"):
            if key in cols and not isinstance(cols[key], str):
                cols[key] = _json_dumps(cols[key])
        if "enabled" in cols:
            cols["enabled"] = 1 if cols["enabled"] else 0
        sets = ", ".join(f"{k}=?" for k in cols)
        self.execute(f"UPDATE schedules SET {sets} WHERE id=?", (*cols.values(), schedule_id))

    def delete_schedule(self, schedule_id: int) -> None:
        self.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
