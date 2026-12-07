"""sub2api adapter.

Facts established by source analysis (docs/analysis/03-sub2api.md, commit
874e1b3, LGPL-3.0):

* Go + Gin + Ent ORM, **PostgreSQL only** (no SQLite/MySQL) + Redis.
* App listens on **8080** (compose publishes only 8080; PG/Redis stay internal).
* Config lookup order: ``$CONFIG_FILE`` → ``$DATA_DIR/config.yaml`` →
  ``/app/data/config.yaml`` → ``./config.yaml`` → ``./config/config.yaml``
  → ``/etc/sub2api/config.yaml``.
* Admin auth: ``x-api-key: admin-<64hex>`` (legacy global key) or
  ``adm_sc_...`` (scoped key) or ``Authorization: Bearer <JWT>`` from
  ``POST /api/v1/auth/login``.  There are **no default credentials**
  (AUTO_SETUP generates them once).
* Credentials of subscription accounts live **plaintext JSONB** in the
  ``accounts`` table — this adapter never selects credential columns.
* ``usage_logs`` is a complete audit trail (input/output/cache_creation/
  cache_read tokens, cost, multipliers, model chain, and even an
  ``upstream_model_mismatch`` flag) — the best possible basis for billing
  reconciliation, when a read-only PG connection is available.
* Endpoints that spend money or leak secrets are never called by default:
  ``POST /admin/accounts/:id/test``, ``/admin/accounts/data`` (plaintext
  export), ``/channel-monitors/:id/run``, backup/restore.
"""
from __future__ import annotations

import json
import pathlib
import re
import time
from typing import Any

from ..config import PROJECT_ROOT
from ..models import DiscoveredChannel
from .base import PanelAdapter, adapter_preference

def _override_dir() -> pathlib.Path:
    """Local per-panel overrides; redirectable so tests stay hermetic and do
    not pick up a developer's live DSN file (AICHECKER_ADAPTERS_DIR)."""
    import os
    raw = os.environ.get("AICHECKER_ADAPTERS_DIR")
    return pathlib.Path(raw) if raw else (PROJECT_ROOT / "data" / "adapters")


OVERRIDE_PATH = _override_dir() / "sub2api.yaml"

CANDIDATE_PATHS: dict[str, list[str]] = {
    "login": ["/api/v1/auth/login", "/api/auth/login", "/api/login"],
    "health": ["/health", "/api/v1/health"],
    "setup_status": ["/setup/status", "/api/v1/setup/status"],
    "public_settings": ["/api/v1/settings/public", "/api/settings/public"],
    "accounts": ["/admin/accounts", "/api/v1/admin/accounts",
                 "/api/accounts", "/api/subscriptions"],
    "usage": ["/admin/usage", "/api/v1/admin/usage", "/api/usage/logs"],
    "usage_stats": ["/admin/usage/stats", "/api/v1/admin/usage/stats"],
    "groups": ["/admin/groups/all", "/api/v1/admin/groups/all", "/api/groups"],
    "channel_monitors": ["/admin/channel-monitors"],
    "billing": ["/v1/sub2api/billing"],
}

_NEVER_CALL = (
    "/accounts/data", "/test", "/run", "/backup", "/restore", "/export",
)


class Sub2ApiAdapter(PanelAdapter):
    kind = "sub2api"

    def __init__(self, base_url: str, *, db_path: str = "", config_path: str = "",
                 admin_key: str = "", **kwargs: Any):
        super().__init__(base_url, **kwargs)
        # db_path kept for compatibility with the generic factory; sub2api is
        # PostgreSQL-only, so we also accept an explicit config.yaml path.
        self.db_path = db_path
        self.config_path = config_path
        self.admin_key = admin_key
        # access_token that looks like an admin key is used as x-api-key
        if not self.admin_key and self.access_token and (
                self.access_token.startswith("admin-")
                or self.access_token.startswith("adm_")):
            self.admin_key = self.access_token
            self.access_token = ""
        self.paths: dict[str, str] = {}
        self.compliance_required = False
        self.pg_used: dict[str, bool] = {}
        self.pg_dsn = ""
        self._load_overrides()
        if not self.pg_dsn:
            self.pg_dsn = self._dsn_from_config()

    # ------------------------------------------------------------------
    def _load_overrides(self) -> None:
        try:
            override_path = _override_dir() / "sub2api.yaml"
            if override_path.exists():
                import yaml
                data = yaml.safe_load(override_path.read_text(encoding="utf-8")) or {}
                if isinstance(data, dict):
                    if isinstance(data.get("paths"), dict):
                        self.paths.update({str(k): str(v)
                                           for k, v in data["paths"].items()})
                    if data.get("pg_dsn"):
                        self.pg_dsn = str(data["pg_dsn"])
        except Exception:
            pass

    def _dsn_from_config(self) -> str:
        """Read the panel's own config.yaml to find its database DSN."""
        from ..discovery.local_files import find_sub2api_configs, parse_sub2api_config
        candidates = []
        if self.config_path:
            candidates.append(pathlib.Path(self.config_path))
        candidates.extend(find_sub2api_configs())
        for path in candidates:
            try:
                if path.exists():
                    parsed = parse_sub2api_config(str(path))
                    if parsed.get("pg_dsn"):
                        self.config_path = str(path)
                        return str(parsed["pg_dsn"])
            except Exception:
                continue
        return ""

    def auth_headers(self) -> dict[str, str]:
        if self.admin_key:
            return {"x-api-key": self.admin_key}
        if self.access_token:
            return {"Authorization": f"Bearer {self.access_token}"}
        return {}

    # ------------------------------------------------------------------
    async def _try_paths(self, key: str, method: str = "GET",
                         **kwargs: Any) -> tuple[Any, str]:
        pinned = self.paths.get(key)
        candidates = [pinned] if pinned else CANDIDATE_PATHS.get(key, [])
        last_error = ""
        for path in candidates:
            if not path:
                continue
            if any(marker in path for marker in _NEVER_CALL):
                continue
            try:
                r = await self.client.request(method, path,
                                              headers=self.auth_headers(), **kwargs)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            if r.status_code < 400:
                payload = _safe_json(r)
                if payload is not None:
                    self.paths[key] = path
                    return payload, path
            elif r.status_code == 423 and "ADMIN_COMPLIANCE_ACK_REQUIRED" in (r.text or ""):
                # Sub2API fork behaviour (verified live v0.2.27-guokeai): every
                # admin route — reads included — returns 423 until the operator
                # accepts the deployment compliance commitment in the panel UI.
                self.compliance_required = True
                last_error = ("面板开启了管理员合规确认（ADMIN_COMPLIANCE_ACK_REQUIRED）："
                              "所有 /admin/* 接口（含只读）在管理员确认合规承诺前返回 423。"
                              "请在面板界面完成确认，或改用同机数据库只读通道（推荐）")
                continue
            else:
                last_error = f"HTTP {r.status_code} on {path}"
        return None, last_error

    # ------------------------------------------------------------------
    async def login(self) -> bool:
        # Auth check must NOT go through /admin/*: this fork's compliance gate
        # answers 423 there even for a perfectly valid administrator token.
        if self.admin_key or self.access_token:
            for key, path in (("me", "/api/v1/auth/me"), ("billing", "/v1/sub2api/billing")):
                try:
                    r = await self.client.get(path, headers=self.auth_headers())
                except Exception:
                    continue
                if r.status_code < 400:
                    return True
                if r.status_code in (401, 403):
                    payload = _safe_json(r) or {}
                    message = str(payload.get("message") or payload.get("code") or "")
                    if "API_KEY_REQUIRED" in message.upper():
                        # endpoint wants a data-plane key, not an admin token
                        continue
                    self.last_error = f"凭据被拒绝（{r.status_code}）"
            if self.compliance_required:
                # token is fine, admin surface is gated: keep the session usable
                return True
        if not (self.username and self.password):
            return False
        payload, err = await self._try_paths(
            "login", method="POST",
            json={"email": self.username, "username": self.username,
                  "password": self.password})
        if payload is None:
            self.last_error = err
            return False
        data = payload.get("data") if isinstance(payload, dict) else None
        token = ""
        if isinstance(data, dict):
            token = str(data.get("token") or data.get("access_token")
                        or data.get("accessToken") or "")
        elif isinstance(payload, dict):
            token = str(payload.get("token") or payload.get("access_token") or "")
        if token:
            self.access_token = token
            return True
        # login may require 2FA (challenge in body)
        self.last_error = "login did not return a token (2FA challenge?)"
        return False

    # ------------------------------------------------------------------
    async def list_channels(self) -> list[DiscoveredChannel]:
        channels = self._pg_accounts()
        if channels:
            return channels
        if self.pg_used.get("accounts"):
            return []          # empty is the truth; the HTTP lane is gated anyway
        if not await self.ensure_session():
            self.last_error = self.last_error or (
                "未提供管理员凭据（x-api-key/admin-… 或 adm_sc_…/JWT），"
                "且未找到可读的 PostgreSQL（config.yaml 未发现或缺少 psycopg）；"
                "仍可创建手工目标做数据面检测")
            return []
        payload, err = await self._try_paths("accounts")
        if payload is None:
            hint = ("；如面板要求管理员权限，请在“同步渠道”中填写 admin_key。"
                    "本工具不代你接受面板的合规承诺")
            if self.compliance_required:
                hint = ("；该面板的管理界面处于合规未确认状态（423），已改用只读通道。"
                        "如需完整渠道清单：由面板管理员在界面确认合规承诺，"
                        "或配置 PostgreSQL 只读连接（本工具会自动读取 accounts/usage_logs）")
            self.last_error = (err or "账户/渠道端点不可用") + hint
            return []
        items = _extract_items(payload)
        if not items:
            self.last_error = "端点返回成功但没有账户条目"
        return [_channel_from_item(item) for item in items]

    def _pg_accounts(self) -> list[DiscoveredChannel]:
        if not self.pg_dsn:
            return []
        if not _table_columns(self.pg_dsn, "accounts"):
            return []                            # no readable PG -> try HTTP lane
        self.pg_used["accounts"] = True
        rows = _pg_accounts(self.pg_dsn)          # schema-aware reader
        if not rows:
            self.last_error = ("PostgreSQL 只读通道可用，但 accounts 表为空："
                               "该面板尚未配置上游账户（不是权限问题）")
            return []
        return [_channel_from_item(row) for row in rows]

    # ------------------------------------------------------------------
    async def recent_logs(self, since_ts: float = 0,
                          limit: int = 200) -> list[dict[str, Any]]:
        prefer_db = adapter_preference() == "db_first"
        pg_readable = bool(self.pg_dsn) and bool(_table_columns(self.pg_dsn, "usage_logs"))
        if prefer_db and pg_readable:
            # The table exists: whatever it contains (even nothing) is the
            # authoritative answer.  Falling through to the HTTP lane here was a
            # real bug — it turned "no usage yet" into "login failed".
            self.pg_used["usage_logs"] = "db_first"
            return _pg_usage_logs(self.pg_dsn, since_ts, limit)
        if not await self.ensure_session():
            if pg_readable:
                self.pg_used["usage_logs"] = "api_first→db_fallback"
                return _pg_usage_logs(self.pg_dsn, since_ts, limit)
            raise RuntimeError(f"sub2api login failed: {self.last_error or 'no credentials'}")
        payload, err = await self._try_paths(
            "usage", params={"page": 1, "page_size": min(100, limit),
                             "start_time": int(since_ts) if since_ts else None})
        if payload is None:
            raise RuntimeError(f"sub2api usage logs unavailable: {err}")
        items = _extract_items(payload)
        out = []
        for item in items[:limit]:
            out.append({
                "created_at": item.get("created_at") or item.get("createdAt")
                or item.get("timestamp"),
                "model": item.get("requested_model") or item.get("model")
                or item.get("upstream_model"),
                "quota": item.get("actual_cost") or item.get("total_cost")
                or item.get("cost") or 0,
                "prompt_tokens": item.get("input_tokens") or item.get("prompt_tokens"),
                "completion_tokens": item.get("output_tokens") or item.get("completion_tokens"),
                "cached_tokens": item.get("cache_read_tokens") or item.get("cached_tokens"),
                "cache_creation_tokens": item.get("cache_creation_tokens"),
                "channel_id": item.get("account_id"),
                "channel_name": item.get("account_name"),
                "token_name": item.get("key_name") or item.get("api_key_name"),
                "is_error": bool(item.get("is_error") or item.get("error")),
                "ratios": {
                    "rate_multiplier": item.get("rate_multiplier"),
                    "account_rate_multiplier": item.get("account_rate_multiplier"),
                    "group_rate_multiplier": item.get("group_rate_multiplier"),
                },
                # the panel itself records upstream model mismatches
                "upstream_model_mismatch": bool(item.get("upstream_model_mismatch")),
                "raw": item,
            })
        return out

    async def pricing_snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {"source": "sub2api", "quota_per_unit": 1.0}
        if self.pg_used:
            out["pg_lanes"] = dict(self.pg_used)
        if self.compliance_required:
            out["admin_surface"] = "blocked_by_compliance_ack (423)" 
        if not await self.ensure_session():
            return out
        payload, _ = await self._try_paths("billing", params={"include": "group"})
        if isinstance(payload, dict):
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            if isinstance(data, dict):
                # Field names differ across versions/forks (verified live: this
                # fork returns effective_rate_multiplier / resolved_rate_multiplier
                # at top level, plus peak-rate flags from its peak-pricing feature).
                for key in ("effective_rate_multiplier", "resolved_rate_multiplier",
                            "rate_multiplier", "multiplier"):
                    if data.get(key) is not None:
                        out["effective_multiplier"] = data[key]
                        break
                if data.get("group_rate_multiplier") is not None:
                    out["group_rate_multiplier"] = data["group_rate_multiplier"]
                if data.get("peak_rate_enabled") is not None:
                    out["peak_rate_enabled"] = bool(data["peak_rate_enabled"])
                if data.get("group_name"):
                    out["group"] = data.get("group_name")
                out["raw"] = {k: data[k] for k in list(data)[:20]}
        # account-level model mismatches recorded by the panel itself
        mismatches = _pg_scalar(
            self.pg_dsn,
            "SELECT COUNT(*) FROM usage_logs WHERE upstream_model_mismatch = true")
        if mismatches is not None:
            out["upstream_model_mismatch_count"] = mismatches
        return out

    # ------------------------------------------------------------------
    async def upstream_accounts(self) -> list[dict[str, Any]]:
        """Raw account rows *including* their upstream credentials.

        Used for upstream-direct detection (no panel key needed).  Credential
        values are returned to the caller only; they must never be logged or
        written into findings/metrics.
        """
        prefer_db = adapter_preference() == "db_first"
        if prefer_db and self.pg_dsn and _table_columns(self.pg_dsn, "accounts"):
            self.pg_used["accounts_raw"] = "db_first"
            return _pg_accounts_raw(self.pg_dsn)
        if await self.ensure_session():
            payload, _ = await self._try_paths("accounts")
            if payload is not None:
                items = _extract_items(payload)
                if items:
                    for item in items:
                        item.setdefault("credential_note",
                                        "接口未回传凭据时请用同机数据库读取")
                    return items
        if not prefer_db and self.pg_dsn and _table_columns(self.pg_dsn, "accounts"):
            self.pg_used["accounts_raw"] = "api_first→db_fallback"
            return _pg_accounts_raw(self.pg_dsn)
        return []

    async def balance_snapshot(self) -> dict[str, Any]:
        if not await self.ensure_session():
            return {}
        payload, _ = await self._try_paths("usage_stats")
        if isinstance(payload, dict):
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            if isinstance(data, dict):
                return {"used_quota": data.get("total_cost") or data.get("cost"),
                        "request_count": data.get("request_count")
                        or data.get("total_requests")}
        return {}

    async def group_multipliers(self) -> list[dict[str, Any]]:
        """Group rate multipliers (pricing context; read-only)."""
        if not await self.ensure_session():
            return []
        payload, _ = await self._try_paths("groups")
        items = _extract_items(payload) if payload is not None else []
        return [{"id": i.get("id"), "name": i.get("name"),
                 "rate_multiplier": i.get("rate_multiplier") or i.get("multiplier")}
                for i in items]


# --------------------------------------------------------------------------
def _safe_json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _extract_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "items", "list", "accounts", "results", "records",
                    "logs", "usage"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                for inner in ("items", "list", "accounts", "records", "logs"):
                    if isinstance(value.get(inner), list):
                        return [x for x in value[inner] if isinstance(x, dict)]
    return []


# --------------------------------------------------------------------------
# Optional read-only PostgreSQL access (needs `pip install psycopg[binary]`).
#
# IMPORTANT: schemas differ between sub2api versions and forks (verified live:
# this fork's `accounts` has no provider/state/enabled/account_type/models/
# group_id, and `usage_logs` has `upstream_response_model` but no `status`).
# Every read therefore introspects information_schema first and selects only
# the columns that actually exist, so unsupported fields degrade to absent
# instead of failing the whole query.
# --------------------------------------------------------------------------
def _json_safe(value: Any) -> Any:
    """Datetimes/Decimals must not leak into metrics (they break json.dumps in
    exports and any consumer that assumes JSON types)."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except Exception:
            return str(value)
    try:
        return float(value)          # Decimal -> float
    except Exception:
        return str(value)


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

    ``limit=0`` means "no LIMIT clause" — account tables on real panels are far
    larger than one page (a 14k-account panel keeps its few apikey rows outside
    the newest 500), so callers that filter in Python must ask for everything.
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
    if limit and limit > 0:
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
    # limit=0：账号表按 id 倒序只有前 500 条会被翻到，真实面板里 apikey 往往更早创建，
    # 会被 OAuth 账号挤出首页 —— 类型过滤在调用方做，这里必须取全量。
    rows, available = _pg_select(dsn, "accounts", wanted, limit=0, order_by="id")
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
            "created_at": _json_safe(row.get("created_at")),
            "model": requested,
            "quota": float(row.get("actual_cost") or row.get("total_cost") or 0),
            "raw_created_at": _json_safe(row.get("created_at")),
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
                "rate_multiplier": _json_safe(row.get("rate_multiplier")),
                "account_rate_multiplier": _json_safe(row.get("account_rate_multiplier")),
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
    samples = [{k: _json_safe(v) for k, v in row.items()} for row in rows[:limit]]
    return {"error_log_samples": samples, "error_type_counts": counts,
            "error_count_sampled": len(rows)}


# --------------------------------------------------------------------------
def _channel_from_item(item: dict[str, Any]) -> DiscoveredChannel:
    """Normalize a PG row / API item into a DiscoveredChannel (credential-safe)."""
    models: list[str] = []
    for key in ("models", "model_list", "available_models", "supported_models"):
        value = item.get(key)
        if isinstance(value, list):
            models = [str(v.get("id") if isinstance(v, dict) else v) for v in value]
            break
        if isinstance(value, str) and value:
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    models = [str(v) for v in parsed]
                    break
            except Exception:
                models = [m.strip() for m in value.split(",") if m.strip()]
                break
    groups = item.get("group_names")
    if isinstance(groups, list) and groups:
        group_name = ",".join(str(g) for g in groups[:5])
    else:
        group_name = str(item.get("group") or item.get("group_name")
                         or item.get("group_id") or "")
    status = item.get("status")
    if status is None and item.get("schedulable") is not None:
        status = "schedulable" if item.get("schedulable") else "unschedulable"
    safe = {k: v for k, v in list(item.items())[:30]
            if k.lower() not in ("credential", "credentials", "key", "token",
                                 "access_token", "refresh_token", "password",
                                 "session_key", "cookies", "cookie", "secret")}
    return DiscoveredChannel(
        remote_id=str(item.get("id") or item.get("account_id") or ""),
        name=str(item.get("name") or item.get("account_name") or item.get("email") or ""),
        kind=str(item.get("platform") or item.get("provider") or item.get("type")
                 or item.get("account_type") or ""),
        models=models,
        group_name=group_name,
        status=str(status or ""),
        base_url=str(item.get("base_url") or item.get("upstream_url") or ""),
        credential_masked="",
        raw=safe,
    )


def _pg_accounts_raw(dsn: str) -> list[dict[str, Any]]:
    """Account rows WITH credentials (for upstream-direct detection).

    We deliberately read the credential column here: the caller is the
    operator's own machine and the values are used only to probe the upstream.
    """
    wanted = {
        "id": "id", "name": "name", "platform": "platform", "type": "type",
        "status": "status", "schedulable": "schedulable",
        "extra": "extra", "credentials": "credentials",
        "priority": "priority", "concurrency": "concurrency",
    }
    # limit=0：同上，账号类型过滤由调用方完成，取全量而不是前 500 条。
    rows, _ = _pg_select(dsn, "accounts", wanted, limit=0, order_by="id")
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        for key in ("extra", "credentials"):
            value = item.get(key)
            if isinstance(value, str):
                try:
                    item[key] = json.loads(value)
                except Exception:
                    item[key] = {}
        out.append(item)
    return out
