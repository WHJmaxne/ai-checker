"""One-off patch: replace the sub2api adapter's PG layer with a
schema-introspecting implementation (verified need: the guokeai fork's schema
differs from upstream)."""
import pathlib
import re

NEW_TAIL = r'''# --------------------------------------------------------------------------
# Optional read-only PostgreSQL access (needs `pip install psycopg[binary]`).
#
# IMPORTANT: schemas differ between sub2api versions and forks (verified live:
# this fork's `accounts` has no provider/state/enabled/account_type/models/
# group_id, and `usage_logs` has `upstream_response_model` but no `status`).
# Every read therefore introspects information_schema first and selects only
# the columns that actually exist, so unsupported fields degrade to absent
# instead of failing the whole query.
# --------------------------------------------------------------------------
def _pg_connect(dsn: str) -> Any | None:
    if not dsn:
        return None
    try:
        import psycopg  # type: ignore
    except Exception:
        return None
    try:
        return psycopg.connect(dsn, autocommit=True,
                               options="-c default_transaction_read_only=on")
    except Exception:
        return None


def _pg_query(dsn: str, sql: str) -> list[dict[str, Any]] | None:
    con = _pg_connect(dsn)
    if con is None:
        return None
    try:
        with con.cursor() as cur:
            cur.execute(sql)
            columns = [d.name for d in (cur.description or [])]
            return [dict(zip(columns, row)) for row in cur.fetchall()]
    except Exception:
        return None
    finally:
        try:
            con.close()
        except Exception:
            pass


def _pg_scalar(dsn: str, sql: str) -> Any | None:
    rows = _pg_query(dsn, sql)
    if not rows:
        return None
    return next(iter(rows[0].values()), None)


def _table_columns(dsn: str, table: str) -> set[str]:
    """Column names of one table (empty set when the table is absent)."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", table or ""):
        return set()
    rows = _pg_query(
        dsn,
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_name = '{table}' AND table_schema = 'public'")
    return {str(r["column_name"]) for r in (rows or [])}


def _pg_select(dsn: str, table: str, wanted: dict[str, str],
               limit: int = 500, order_by: str = "",
               where: str = "") -> tuple[list[dict[str, Any]], set[str]]:
    """SELECT only the columns that exist, aliased to our output names.

    Returns (rows, available_columns); rows is [] when nothing is selectable.
    """
    available = _table_columns(dsn, table)
    if not available:
        return [], set()
    cols = [(out, col) for out, col in wanted.items() if col in available]
    if not cols:
        return [], available
    select = ", ".join('"' + col + '" AS "' + out + '"' for out, col in cols)
    sql = 'SELECT ' + select + ' FROM "' + table + '"'
    if where:
        sql += " WHERE " + where
    if order_by and order_by in available:
        sql += ' ORDER BY "' + order_by + '" DESC'
    sql += " LIMIT " + str(int(limit))
    return _pg_query(dsn, sql) or [], available


def _models_from_extra(extra: Any) -> list[str]:
    """Model list hidden in an `extra` JSONB column (fork-specific shapes)."""
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except Exception:
            return []
    if not isinstance(extra, dict):
        return []
    for key in ("models", "model_list", "available_models", "supported_models",
                "model_allowlist"):
        value = extra.get(key)
        if isinstance(value, list):
            return [str(v.get("id") if isinstance(v, dict) else v) for v in value]
        if isinstance(value, str) and value:
            return [m.strip() for m in value.split(",") if m.strip()]
    return []


def _pg_accounts(dsn: str) -> list[dict[str, Any]]:
    wanted = {
        "id": "id", "name": "name", "platform": "platform", "kind": "type",
        "status": "status", "schedulable": "schedulable",
        "rate_multiplier": "rate_multiplier", "extra": "extra",
        "models": "models", "group_id": "group_id", "priority": "priority",
        "concurrency": "concurrency", "created_at": "created_at",
    }
    rows, available = _pg_select(dsn, "accounts", wanted, limit=500, order_by="id")
    if not rows:
        return []
    groups = _pg_account_group_names(dsn)
    out: list[dict[str, Any]] = []
    for row in rows:
        models = _models_from_extra(row.get("extra"))
        if not models:
            value = row.get("models")
            if isinstance(value, list):
                models = [str(v) for v in value]
            elif isinstance(value, str) and value:
                try:
                    parsed = json.loads(value)
                    models = [str(v) for v in parsed] if isinstance(parsed, list) else []
                except Exception:
                    models = [m.strip() for m in value.split(",") if m.strip()]
        account_id = str(row.get("id") or "")
        out.append({
            "id": account_id,
            "name": row.get("name"),
            "platform": row.get("platform"),
            "type": row.get("kind"),
            "status": row.get("status"),
            "schedulable": row.get("schedulable"),
            "rate_multiplier": row.get("rate_multiplier"),
            "models": models,
            "group_names": groups.get(account_id, []),
            "schema_columns": sorted(available),
        })
    return out


def _pg_account_group_names(dsn: str) -> dict[str, list[str]]:
    """Map account_id -> group names (the fork links them via account_groups)."""
    rows = _pg_query(
        dsn,
        "SELECT ag.account_id AS account_id, g.name AS group_name "
        "FROM account_groups ag JOIN groups g ON g.id = ag.group_id")
    out: dict[str, list[str]] = {}
    for row in rows or []:
        out.setdefault(str(row.get("account_id")), []).append(str(row.get("group_name")))
    return out


def _pg_usage_logs(dsn: str, since_ts: float, limit: int) -> list[dict[str, Any]]:
    """Read the billing audit trail, tolerant of schema drift."""
    wanted = {
        "created_at": "created_at", "requested_model": "requested_model",
        "model": "model", "upstream_model": "upstream_model",
        "response_model": "upstream_response_model",
        "input_tokens": "input_tokens", "output_tokens": "output_tokens",
        "cache_creation_tokens": "cache_creation_tokens",
        "cache_read_tokens": "cache_read_tokens",
        "cache_creation_5m": "cache_creation_5m_tokens",
        "cache_creation_1h": "cache_creation_1h_tokens",
        "total_cost": "total_cost", "actual_cost": "actual_cost",
        "rate_multiplier": "rate_multiplier",
        "account_rate_multiplier": "account_rate_multiplier",
        "account_id": "account_id", "user_id": "user_id",
        "api_key_id": "api_key_id", "group_id": "group_id",
        "upstream_model_mismatch": "upstream_model_mismatch",
        "stream": "stream", "duration_ms": "duration_ms",
        "first_token_ms": "first_token_ms",
        "model_mapping_chain": "model_mapping_chain",
        "billing_type": "billing_type", "request_type": "request_type",
    }
    where = ""
    if since_ts:
        where = "created_at >= to_timestamp(" + str(int(since_ts)) + ")"
    rows, available = _pg_select(dsn, "usage_logs", wanted, limit=limit,
                                 order_by="id", where=where)
    if not rows and since_ts:
        # some schemas keep created_at as epoch seconds
        rows, available = _pg_select(dsn, "usage_logs", wanted, limit=limit,
                                     order_by="id")
    out: list[dict[str, Any]] = []
    for row in rows:
        requested = row.get("requested_model") or row.get("model")
        out.append({
            "created_at": row.get("created_at"),
            "model": requested,
            "quota": float(row.get("actual_cost") or row.get("total_cost") or 0),
            "prompt_tokens": row.get("input_tokens"),
            "completion_tokens": row.get("output_tokens"),
            "cached_tokens": row.get("cache_read_tokens"),
            "cache_creation_tokens": row.get("cache_creation_tokens"),
            "channel_id": row.get("account_id"),
            "user_id": row.get("user_id"),
            "api_key_id": row.get("api_key_id"),
            # usage_logs records *billed* usage; failures live in ops_error_logs
            # (see _pg_error_summary), so is_error is always False here.
            "is_error": False,
            "stream": row.get("stream"),
            "duration_ms": row.get("duration_ms"),
            "first_token_ms": row.get("first_token_ms"),
            "ratios": {
                "rate_multiplier": row.get("rate_multiplier"),
                "account_rate_multiplier": row.get("account_rate_multiplier"),
                "group_id": row.get("group_id"),
            },
            "upstream_model_mismatch": bool(row.get("upstream_model_mismatch")),
            "model_chain": [requested, row.get("upstream_model"),
                            row.get("response_model"),
                            row.get("model_mapping_chain")],
            "schema_columns": sorted(available),
            "raw": row,
        })
    return out


def _pg_error_summary(dsn: str, since_ts: float,
                      limit: int = 20) -> dict[str, Any]:
    """Upstream failures in the window (ops_error_logs) — evidence that a panel
    kept billing while the upstream was erroring."""
    available = _table_columns(dsn, "ops_error_logs")
    if not available:
        return {}
    where = ""
    if since_ts:
        where = "created_at >= to_timestamp(" + str(int(since_ts)) + ")"
    rows, _ = _pg_select(
        dsn, "ops_error_logs",
        {"created_at": "created_at", "model": "model", "platform": "platform",
         "error_type": "error_type", "error_phase": "error_phase",
         "status_code": "status_code", "error_source": "error_source",
         "error_owner": "error_owner", "error_message": "error_message",
         "upstream_status_code": "upstream_status_code",
         "account_id": "account_id", "request_path": "request_path"},
        limit=limit, order_by="id", where=where)
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get("error_type") or row.get("status_code") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return {"error_log_samples": rows[:limit], "error_type_counts": counts,
            "error_count_sampled": len(rows)}
'''

path = pathlib.Path("aichecker/adapters/sub2api.py")
text = path.read_text(encoding="utf-8")
marker = "# --------------------------------------------------------------------------\n# Optional read-only PostgreSQL access"
start = text.find(marker)
assert start != -1, "marker not found"
path.write_text(text[:start] + NEW_TAIL, encoding="utf-8")
print("PG layer replaced; file lines:", len(path.read_text(encoding='utf-8').splitlines()))
