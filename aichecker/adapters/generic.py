"""Generic OpenAI/Anthropic-compatible endpoint adapter (no panel).

Useful for auditing a bare relay, or a data plane whose control panel is
not on this machine.  Provides only the data-plane facts we can observe
without an admin API.
"""
from __future__ import annotations

from typing import Any

from ..models import DiscoveredChannel
from .base import PanelAdapter


class GenericOpenAIAdapter(PanelAdapter):
    kind = "openai-compatible"

    async def login(self) -> bool:
        if not self.access_token:
            return False
        try:
            r = await self.client.get("/v1/models", headers=self.auth_headers())
            return r.status_code == 200
        except Exception:
            return False

    async def list_channels(self) -> list[DiscoveredChannel]:
        """A bare endpoint exposes one implicit upstream: itself."""
        if not await self.ensure_session():
            return []
        try:
            r = await self.client.get("/v1/models", headers=self.auth_headers())
            payload = r.json()
        except Exception:
            return []
        models: list[str] = []
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id"):
                    models.append(str(item["id"]))
                elif isinstance(item, str):
                    models.append(item)
        return [DiscoveredChannel(
            remote_id="self", name="direct endpoint", kind=self.kind,
            models=models, status="unknown", base_url=self.base_url,
            credential_masked=_mask(self.access_token),
            raw={"models_count": len(models)},
        )]

    async def recent_logs(self, since_ts: float = 0, limit: int = 200) -> list[dict[str, Any]]:
        return []

    async def pricing_snapshot(self) -> dict[str, Any]:
        return {}

    async def balance_snapshot(self) -> dict[str, Any]:
        return {}


def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"
