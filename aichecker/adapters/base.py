"""Panel adapters — the only place that talks the *management* API of a
panel (as opposed to the data plane our probes use).

An adapter is optional: manual targets work without one.  When a panel was
discovered on the same machine, the adapter provides

* channel/account enumeration (what upstreams exist),
* pricing tables (needed to rebuild expected cost),
* usage logs (needed for billing reconciliation and ghost-request checks),
* a way to mint a test API key so probes can go through the panel itself.
"""
from __future__ import annotations

from typing import Any

import httpx

from ..models import DiscoveredChannel


class PanelAdapter:
    kind: str = "generic"

    def __init__(self, base_url: str, store: Any = None, instance_id: int | None = None,
                 username: str = "", password: str = "", access_token: str = "",
                 timeout_s: float = 20.0, **_extra: Any):
        self.base_url = base_url.rstrip("/")
        self.store = store
        self.instance_id = instance_id
        self.username = username
        self.password = password
        self.access_token = access_token
        self.timeout_s = timeout_s
        self._client: httpx.AsyncClient | None = None
        self.logged_in = False
        self.last_error = ""

    # -- lifecycle ------------------------------------------------------
    async def __aenter__(self) -> "PanelAdapter":
        self._client = httpx.AsyncClient(
            base_url=self.base_url, timeout=self.timeout_s, follow_redirects=True,
            headers={"User-Agent": "aichecker/0.1"})
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("adapter not entered (use 'async with')")
        return self._client

    def auth_headers(self) -> dict[str, str]:
        if self.access_token:
            return {"Authorization": f"Bearer {self.access_token}"}
        return {}

    # -- interface ------------------------------------------------------
    async def login(self) -> bool:
        raise NotImplementedError

    async def list_channels(self) -> list[DiscoveredChannel]:
        raise NotImplementedError

    async def recent_logs(self, since_ts: float = 0, limit: int = 200) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def pricing_snapshot(self) -> dict[str, Any]:
        raise NotImplementedError

    async def balance_snapshot(self) -> dict[str, Any]:
        return {}

    async def test_channel(self, channel_id: str) -> dict[str, Any]:
        return {"supported": False}

    async def fetch_channel_models(self, channel_id: str) -> list[str]:
        return []

    async def create_test_token(self, name: str = "aichecker-probe") -> dict[str, Any]:
        return {"supported": False}

    async def ensure_session(self) -> bool:
        if self.logged_in:
            return True
        try:
            ok = await self.login()
            self.logged_in = bool(ok)
            return self.logged_in
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False


def adapter_preference() -> str:
    """``db_first`` (default) or ``api_first`` — see config.adapters.preference.

    Rationale (live-verified): only the DB lane yields upstream keys, and it is
    the only lane that keeps working when a panel gates its admin surface
    (compliance ack / step-up 2FA).  ``api_first`` is useful when the operator
    wants the panel's runtime view (balance, auto-disabled channels) to win.
    """
    try:
        from ..config import load_config
        pref = str(load_config().get("adapters", "preference", default="db_first") or "")
    except Exception:
        pref = "db_first"
    return "api_first" if pref == "api_first" else "db_first"


def adapter_for(kind: str, base_url: str, **kwargs: Any) -> PanelAdapter:
    """Factory used by the runner / discovery layer.

    Extra kwargs (db_path / config_path / admin_key / credentials) are filtered
    per adapter signature, so callers can pass a superset.
    """
    import inspect

    from .newapi import NewApiAdapter
    from .sub2api import Sub2ApiAdapter
    from .generic import GenericOpenAIAdapter

    low = (kind or "").lower()
    if "sub2api" in low:
        cls: type[PanelAdapter] = Sub2ApiAdapter
    elif "new" in low or "one-api" in low or "onehub" in low or "veloera" in low or "done" in low:
        cls = NewApiAdapter
    else:
        cls = GenericOpenAIAdapter
    signature = inspect.signature(cls.__init__)
    accepted = set(signature.parameters) - {"self", "base_url"}
    filtered = {k: v for k, v in kwargs.items() if k in accepted}
    if signature.parameters.get("kwargs"):
        filtered = dict(kwargs)
    return cls(base_url, **filtered)
