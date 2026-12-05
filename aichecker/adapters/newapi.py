"""new-api / one-api adapter.

Endpoint paths follow the new-api management API; every call degrades
gracefully and records its raw response so an operator can adjust paths
without touching code (``data/adapters/new-api.yaml`` overrides are read
when present).
"""
from __future__ import annotations

import json
import pathlib
import time
from typing import Any

from ..config import PROJECT_ROOT
from ..models import DiscoveredChannel
from .base import PanelAdapter, adapter_preference

def _override_dir() -> pathlib.Path:
    import os
    raw = os.environ.get("AICHECKER_ADAPTERS_DIR")
    return pathlib.Path(raw) if raw else (PROJECT_ROOT / "data" / "adapters")


OVERRIDE_PATH = _override_dir() / "new-api.yaml"


def _override_paths() -> dict[str, str]:
    try:
        override_path = _override_dir() / "new-api.yaml"
        if override_path.exists():
            import yaml
            data = yaml.safe_load(override_path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict) and isinstance(data.get("paths"), dict):
                return {str(k): str(v) for k, v in data["paths"].items()}
    except Exception:
        pass
    return {}


DEFAULT_PATHS = {
    "login": "/api/user/login",
    "status": "/api/status",
    "channels": "/api/channel/",
    "channel": "/api/channel/{id}",
    "channel_test": "/api/channel/test/{id}",
    "channel_balance": "/api/channel/update_balance/{id}",
    "channel_models": "/api/channel/fetch_models/{id}",
    "logs": "/api/log/",
    "logs_self": "/api/log/self",
    "log_stat": "/api/log/stat",
    "tokens": "/api/token/",
    "token_create": "/api/token/",
    "ratio_config": "/api/ratio_config",
    "models": "/api/models",
    "user_models": "/api/user/models",
    "user_self": "/api/user/self",
    "user_groups": "/api/user/self/groups",
    "groups": "/api/group/",
    "checkin": "/api/user/checkin",
    "pricing": "/api/pricing",
}


class NewApiAdapter(PanelAdapter):
    kind = "new-api"

    def __init__(self, base_url: str, *, db_path: str = "", **kwargs: Any):
        super().__init__(base_url, **kwargs)
        self.paths = {**DEFAULT_PATHS, **_override_paths()}
        # Same-machine deployments: read pricing/logs straight from SQLite
        # (new-api never returns channel keys over the API, and /api/ratio_config
        # is gated behind ExposeRatioEnabled).
        self.db_path = db_path

    def _path(self, key: str, **fmt: Any) -> str:
        path = self.paths.get(key) or DEFAULT_PATHS.get(key, "")
        return path.format(**fmt) if fmt else path

    # ------------------------------------------------------------------
    async def login(self) -> bool:
        if self.access_token:
            # verify the token by hitting an authenticated endpoint
            r = await self.client.get(self._path("user_self"),
                                      headers=self.auth_headers())
            if r.status_code == 200:
                payload = _safe_json(r)
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict) and (data.get("id") or data.get("username")):
                    return True
                if isinstance(payload, dict) and payload.get("success") is False:
                    self.last_error = str(payload.get("message") or "token rejected")
                elif r.status_code == 200:
                    return True
        if not (self.username and self.password):
            return False
        r = await self.client.post(self._path("login"),
                                   json={"username": self.username,
                                         "password": self.password})
        payload = _safe_json(r) or {}
        ok = bool(payload.get("success")) if isinstance(payload, dict) else r.status_code == 200
        if not ok:
            message = str(payload.get("message") or f"HTTP {r.status_code}")
            if "encrypt" in message.lower() or "encryption" in str(payload).lower():
                message += ("（该面板开启了 PASSWORD_LOGIN_ENCRYPTION_ENABLED："
                            "请在界面提供系统访问令牌，或改用密钥登录后的 access token）")
            self.last_error = message
            return False
        data = payload.get("data") if isinstance(payload, dict) else None
        # new-api returns a JWT access token (used as "Authorization: Bearer")
        # plus a refresh cookie; older one-api used the session cookie alone.
        if isinstance(data, dict):
            token = str(data.get("access_token") or data.get("token") or "")
            if token:
                self.access_token = token
        return True

    # ------------------------------------------------------------------
    async def list_channels(self) -> list[DiscoveredChannel]:
        """Admin route lists real channels; user-level accounts get a degraded
        view built from /api/user/models (so detection can still run with a
        normal account's key)."""
        if not await self.ensure_session():
            raise RuntimeError(f"new-api login failed: {self.last_error or 'no credentials'}")
        channels = await self._list_channels_admin()
        if channels:
            return channels
        return await self._list_channels_user()

    async def _list_channels_admin(self) -> list[DiscoveredChannel]:
        channels: list[DiscoveredChannel] = []
        page = 0
        page_size = 100
        while page < 50:
            r = await self.client.get(
                self._path("channels"),
                params={"p": page, "page_size": page_size, "id_sort": "true"},
                headers=self.auth_headers())
            payload = _safe_json(r) or {}
            if isinstance(payload, dict) and payload.get("success") is False:
                self.last_error = str(payload.get("message") or "channel list denied")
                return []
            data = payload.get("data") if isinstance(payload, dict) else None
            items = (data or {}).get("items") if isinstance(data, dict) else None
            if items is None and isinstance(payload.get("data"), list):
                items = payload["data"]
            if not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                key_value = str(item.get("key") or "")
                channels.append(DiscoveredChannel(
                    remote_id=str(item.get("id") or ""),
                    name=str(item.get("name") or ""),
                    kind=_channel_type_name(item.get("type")),
                    models=_split_models(item.get("models")),
                    group_name=str(item.get("group") or ""),
                    status=_status_text(item.get("status")),
                    base_url=str(item.get("base_url") or ""),
                    credential_masked=_mask(key_value),
                    raw={"id": item.get("id"), "type": item.get("type"),
                         "priority": item.get("priority"), "weight": item.get("weight"),
                         "balance": item.get("balance"),
                         "used_quota": item.get("used_quota"),
                         "response_time": item.get("response_time"),
                         "test_time": item.get("test_time"),
                         "model_mapping": item.get("model_mapping"),
                         "setting": item.get("setting"),
                         "tag": item.get("tag")},
                ))
            if len(items) < page_size:
                break
            page += 1
        return channels

    async def _list_channels_user(self) -> list[DiscoveredChannel]:
        """Degraded inventory for non-admin accounts: the models this key may
        use, exposed as a single pseudo-channel (enough to build targets)."""
        models: list[str] = []
        r = await self.client.get(self._path("user_models"), headers=self.auth_headers())
        payload = _safe_json(r) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            models = [str(x) for x in data]
        elif isinstance(data, dict) and isinstance(data.get("models"), list):
            models = [str(x) for x in data["models"]]
        if not models:
            return []
        groups: list[str] = []
        try:
            rg = await self.client.get(self._path("user_groups"),
                                       headers=self.auth_headers())
            pg = _safe_json(rg) or {}
            gdata = pg.get("data") if isinstance(pg, dict) else None
            if isinstance(gdata, dict):
                groups = [str(k) for k in gdata.keys()]
            elif isinstance(gdata, list):
                groups = [str(x) for x in gdata]
        except Exception:
            pass
        return [DiscoveredChannel(
            remote_id="user-models",
            name=f"user-scope models ({len(models)})",
            kind="new-api-user-scope",
            models=models,
            group_name=",".join(groups[:5]),
            status="unknown",
            base_url=self.base_url,
            credential_masked=_mask(self.access_token or self.username),
            raw={"degraded": True, "groups": groups,
                 "note": "非管理员账户：仅能枚举可用模型，无法读取渠道明细"},
        )]

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    async def upstream_accounts(self) -> list[dict[str, Any]]:
        """Channel rows including their upstream key, for direct detection.

        new-api never returns channel keys over the API, so credentials only
        resolve via the panel's SQLite file (same-machine deployment); the API
        lane returns rows without credentials and the caller explains why.
        """
        rows: list[dict[str, Any]] = []
        db_reader = None
        try:
            from ..discovery.local_files import read_panel_channel_credentials
            db_reader = read_panel_channel_credentials
        except Exception:
            db_reader = None
        if adapter_preference() == "db_first" and db_reader and self.db_path:
            rows = db_reader(self.db_path) or []
            if rows:
                return rows
        if not await self.ensure_session():
            if db_reader and self.db_path:
                return db_reader(self.db_path) or []
            return rows
        for channel in await self._list_channels_admin():
            rows.append({
                "id": channel.remote_id, "name": channel.name,
                "platform": channel.kind, "type": channel.kind,
                "status": channel.status, "base_url": channel.base_url,
                "models": channel.models, "credentials": {},
                "credential_note": "new-api 不回传渠道 key：请用同机数据库读取或手工粘贴",
            })
        return rows

    async def recent_logs(self, since_ts: float = 0, limit: int = 200) -> list[dict[str, Any]]:
        # Preferred route for same-machine installs: read the SQLite logs table
        # directly (no privilege/step-up verification needed, and it exposes the
        # per-log ratio fields new-api stores in logs.other).
        if adapter_preference() == "db_first" and self.db_path:
            try:
                from ..discovery.local_files import read_panel_logs
                rows = read_panel_logs(self.db_path, limit=limit, since_ts=since_ts)
                if rows:
                    return rows
            except Exception:
                pass
        if not await self.ensure_session():
            # api_first (or API unavailable): fall back to the database lane
            if self.db_path:
                try:
                    from ..discovery.local_files import read_panel_logs
                    return read_panel_logs(self.db_path, limit=limit, since_ts=since_ts)
                except Exception:
                    pass
            raise RuntimeError(f"new-api login failed: {self.last_error or 'no credentials'}")
        rows = await self._logs_from(self._path("logs"), since_ts, limit)
        if rows:
            return rows
        # user-scope fallback: /api/log/self
        return await self._logs_from(self._path("logs_self"), since_ts, limit)

    async def _logs_from(self, path: str, since_ts: float,
                         limit: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 0
        page_size = min(100, max(1, limit))
        params: dict[str, Any] = {"p": page, "page_size": page_size, "type": 0}
        if since_ts:
            params["start_timestamp"] = int(since_ts)
            params["end_timestamp"] = int(time.time()) + 60
        while page < 20 and len(out) < limit:
            params["p"] = page
            r = await self.client.get(path, params=params, headers=self.auth_headers())
            payload = _safe_json(r) or {}
            if isinstance(payload, dict) and payload.get("success") is False:
                return out
            data = payload.get("data") if isinstance(payload, dict) else None
            items = (data or {}).get("items") if isinstance(data, dict) else None
            if not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                out.append(_normalize_log(item))
            if len(items) < page_size:
                break
            page += 1
        return out[:limit]

    # ------------------------------------------------------------------
    async def pricing_snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {"quota_per_unit": 500000, "source": "new-api"}
        # 1) SQLite "options" table is the authoritative source (survives
        #    ExposeRatioEnabled=false and includes admin overrides).
        if adapter_preference() == "db_first":
            try:
                from ..discovery.local_files import read_newapi_options
                if self.db_path:
                    options = read_newapi_options(self.db_path)
                    if options:
                        out["source"] = "new-api:options-table"
                        out.update(options)
                        return out
            except Exception:
                pass
        # 2) HTTP ratio_config (403 unless ExposeRatioEnabled), then models list.
        if not await self.ensure_session():
            return out
        for key in ("ratio_config", "models"):
            try:
                r = await self.client.get(self._path(key), headers=self.auth_headers())
            except Exception:
                continue
            payload = _safe_json(r)
            if not isinstance(payload, dict):
                continue
            data = payload.get("data")
            if not isinstance(data, dict):
                continue
            for field, out_key in (("model_ratio", "model_ratios"),
                                   ("completion_ratio", "completion_ratios"),
                                   ("cache_ratio", "cache_ratios"),
                                   ("create_cache_ratio", "create_cache_ratios"),
                                   ("model_price", "model_prices"),
                                   ("group_ratio", "group_ratios")):
                if isinstance(data.get(field), dict):
                    out.setdefault(out_key, {}).update(data[field])
            if isinstance(data.get("quota_per_unit"), (int, float)):
                out["quota_per_unit"] = data["quota_per_unit"]
            if isinstance(data.get("models"), list) and "model_list" not in out:
                out["model_list"] = data["models"]
            if out.get("model_ratios"):
                break
        if not out.get("model_ratios"):
            try:
                from ..discovery.local_files import read_newapi_options
                if self.db_path:
                    options = read_newapi_options(self.db_path)
                    if options:
                        out["source"] = "new-api:options-table"
                        out.update(options)
            except Exception:
                pass
        return out

    # ------------------------------------------------------------------
    async def balance_snapshot(self) -> dict[str, Any]:
        if not await self.ensure_session():
            return {}
        try:
            r = await self.client.get(self._path("user_self"), headers=self.auth_headers())
            payload = _safe_json(r) or {}
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, dict):
                return {"quota": data.get("quota"), "used_quota": data.get("used_quota"),
                        "request_count": data.get("request_count")}
        except Exception:
            pass
        return {}

    async def test_channel(self, channel_id: str) -> dict[str, Any]:
        if not await self.ensure_session():
            return {"supported": False, "error": self.last_error}
        r = await self.client.get(self._path("channel_test", id=channel_id),
                                  headers=self.auth_headers())
        payload = _safe_json(r) or {}
        ok = bool(payload.get("success")) if isinstance(payload, dict) else False
        return {"supported": True, "ok": ok,
                "message": (payload.get("message") if isinstance(payload, dict) else ""),
                "raw": payload}

    async def fetch_channel_models(self, channel_id: str) -> list[str]:
        if not await self.ensure_session():
            return []
        r = await self.client.get(self._path("channel_models", id=channel_id),
                                  headers=self.auth_headers())
        payload = _safe_json(r) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            return [str(x) for x in data]
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return [str(x) for x in data["models"]]
        return []

    async def create_test_token(self, name: str = "aichecker-probe") -> dict[str, Any]:
        if not await self.ensure_session():
            return {"supported": False, "error": self.last_error}
        body = {
            "name": name,
            "remain_quota": 5_000_000,
            "expired_time": -1,
            "unlimited_quota": False,
            "model_limits_enabled": False,
            "model_limits": "",
            "allow_ips": "",
            "group": "",
        }
        r = await self.client.post(self._path("token_create"), json=body,
                                   headers=self.auth_headers())
        payload = _safe_json(r) or {}
        ok = bool(payload.get("success")) if isinstance(payload, dict) else False
        key = ""
        if ok and isinstance(payload.get("data"), dict):
            key = str(payload["data"].get("key") or "")
        elif ok and isinstance(payload.get("data"), str):
            key = payload["data"]
        if not key and ok:
            # new-api hides key in list response; fetch most recent token
            try:
                r2 = await self.client.get(self._path("tokens"),
                                           params={"p": 0, "page_size": 5},
                                           headers=self.auth_headers())
                payload2 = _safe_json(r2) or {}
                items = ((payload2.get("data") or {}) or {}).get("items") or []
                if items:
                    key = str(items[0].get("key") or "")
            except Exception:
                pass
        return {"supported": ok, "key": key, "name": name, "raw": payload}


# --------------------------------------------------------------------------
def _safe_json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _split_models(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        return [m.strip() for m in value.split(",") if m.strip()]
    return []


def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


_STATUS = {"1": "enabled", "2": "manually_disabled", "3": "auto_disabled",
           "enabled": "enabled", "disabled": "manually_disabled"}


def _status_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    return _STATUS.get(text, text)


_CHANNEL_TYPES = {
    1: "openai", 2: "midjourney", 3: "azure", 4: "ollama", 5: "midjourney+",
    8: "custom", 14: "anthropic", 15: "baidu", 16: "zhipu", 17: "ali",
    18: "xunfei", 19: "360", 20: "openrouter", 21: "aiproxy", 22: "tencent",
    23: "gemini", 24: "moonshot", 25: "baichuan", 26: "minimax", 27: "deepseek",
    31: "lingyiwanwu", 33: "aws", 34: "cohere", 35: "vertexai", 36: "mistral",
    37: "jina", 38: "cloudflare", 39: "deepseek", 40: "coze", 41: "xinference",
    42: "xai", 43: "groq", 44: "mistral", 45: "moonshot", 46: "suno",
}


def _channel_type_name(value: Any) -> str:
    try:
        return _CHANNEL_TYPES.get(int(value), f"type:{value}")
    except Exception:
        return str(value or "")


def _normalize_log(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize one raw panel log row (shared by admin and self routes)."""
    other = item.get("other")
    if isinstance(other, str):
        try:
            other = json.loads(other)
        except Exception:
            other = {}
    other = other if isinstance(other, dict) else {}
    return {
        "created_at": item.get("created_at"),
        "model": item.get("model_name") or item.get("model"),
        "quota": item.get("quota") or 0,
        "prompt_tokens": item.get("prompt_tokens"),
        "completion_tokens": item.get("completion_tokens"),
        "cached_tokens": other.get("cache_tokens") or other.get("cached_tokens"),
        "cache_creation_tokens": other.get("cache_creation_tokens"),
        "channel_id": item.get("channel"),
        "channel_name": item.get("channel_name"),
        "token_name": item.get("token_name"),
        "user": item.get("username"),
        "is_error": bool(other.get("is_error"))
        or (item.get("type") not in (0, 2, None)),
        "use_time": item.get("use_time"),
        "is_stream": bool(item.get("is_stream")),
        # per-log billing ratios (new-api stores them in logs.other):
        # the basis for self-consistency verification
        "ratios": {k: v for k, v in other.items()
                   if k.endswith("ratio") or k.endswith("price")},
        "raw": item,
    }
