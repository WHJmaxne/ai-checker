"""Turn panel *accounts* into detection targets (upstream-direct detection).

Why: a panel account already carries what a probe needs — the upstream
``base_url`` and a working credential.  Detecting the upstream directly

* needs no panel-issued API key (no balance, no relay in the path),
* measures the *real* upstream (which is what "渠道是否掺水" is about),
* works even when the panel's admin surface is gated (compliance/2FA), as long
  as we can read the account rows (panel DB read-only or admin API).

Credential handling rules (enforced here):
* credentials are read only to build the target and are never copied into
  findings/metrics or any log line;
* unsupported/absent credentials produce a *reason*, not a silent skip.
"""
from __future__ import annotations

import json
import re
from typing import Any

# Upstream base_url conventions per platform (used only when the account does
# not carry an explicit base_url).
PLATFORM_DEFAULTS: dict[str, dict[str, str]] = {
    "anthropic": {"base_url": "https://api.anthropic.com",
                  "protocol": "anthropic_messages"},
    "openai": {"base_url": "https://api.openai.com", "protocol": "openai_chat"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com",
               "protocol": "openai_chat"},
    "grok": {"base_url": "https://api.x.ai", "protocol": "openai_chat"},
    "kimi": {"base_url": "https://api.moonshot.cn/v1", "protocol": "openai_chat"},
    "zhipu": {"base_url": "https://open.bigmodel.cn/api/paas/v4",
              "protocol": "openai_chat"},
    "deepseek": {"base_url": "https://api.deepseek.com", "protocol": "openai_chat"},
    "minimax": {"base_url": "https://api.minimax.chat/v1", "protocol": "openai_chat"},
    "cline": {"base_url": "https://api.cline.bot", "protocol": "openai_chat"},
    "opencode_go": {"base_url": "https://opencode.ai/zen/v1",
                    "protocol": "openai_chat"},
    "command_code": {"base_url": "https://api.commandcode.ai",
                     "protocol": "openai_chat"},
    "antigravity": {"base_url": "", "protocol": "openai_chat"},
    "composite": {"base_url": "", "protocol": "openai_chat"},
}

# Credential keys seen across sub2api versions/forks (order = preference).
_BASE_URL_KEYS = ("base_url", "baseUrl", "api_base", "apiBase", "endpoint",
                  "upstream_url", "url", "host")
_KEY_KEYS = ("api_key", "apiKey", "key", "api_token", "token", "access_token",
             "session_key", "auth_token", "bearer_token", "apikey")

_ANTHROPIC_HINTS = ("anthropic", "claude")
_ERROR_NONE = ""


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _first_present(mapping: dict[str, Any], keys: tuple[str, ...]) -> tuple[str, str]:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return key, value.strip()
        if isinstance(value, (int, float)) and value:
            return key, str(value)
    return "", ""


def extract_upstream_credentials(account: dict[str, Any]) -> dict[str, Any]:
    """Pull base_url / api_key out of one account row (never logs the value).

    Returns a dict with ``base_url``, ``api_key``, ``key_source``,
    ``base_source`` plus ``missing`` (a human-readable reason when the account
    cannot be probed directly).
    """
    credentials = _as_dict(account.get("credentials"))
    extra = _as_dict(account.get("extra"))
    merged = {**extra, **credentials}          # explicit credentials win

    base_source, base_url = _first_present(merged, _BASE_URL_KEYS)
    key_source, api_key = _first_present(merged, _KEY_KEYS)
    platform = str(account.get("platform") or "").lower()
    default = PLATFORM_DEFAULTS.get(platform, {})
    if not base_url:
        base_url = default.get("base_url", "")
        base_source = base_source or ("platform-default" if base_url else "")

    missing = ""
    if not base_url:
        missing = "账户未提供 base_url，且该平台没有可用的默认上游地址"
    elif not api_key:
        missing = ("账户未提供可用的 API 凭据（apikey/oauth token），"
                   "无法直连检测；可改用手工目标并粘贴 key")

    return {
        "base_url": base_url,
        "api_key": api_key,
        "base_source": base_source,
        "key_source": key_source,
        "missing": missing,
    }


def protocol_for(base_url: str, platform: str, explicit: str = "") -> str:
    """Pick the wire protocol for an upstream endpoint."""
    if explicit in ("openai_chat", "anthropic_messages"):
        return explicit
    low = f"{base_url} {platform}".lower()
    if any(hint in low for hint in _ANTHROPIC_HINTS) or re.search(r"/anthropic\b", low):
        return "anthropic_messages"
    return "openai_chat"


def account_models(account: dict[str, Any]) -> list[str]:
    """Model list declared by the account row (extra / credentials / column)."""
    for source in (account.get("extra"), account.get("credentials")):
        data = _as_dict(source)
        for key in ("models", "model_list", "available_models", "supported_models",
                    "model_allowlist"):
            value = data.get(key)
            if isinstance(value, list):
                return [str(v.get("id") if isinstance(v, dict) else v) for v in value]
            if isinstance(value, str) and value.strip():
                try:
                    parsed = json.loads(value)
                    if isinstance(parsed, list):
                        return [str(v) for v in parsed]
                except Exception:
                    return [m.strip() for m in value.split(",") if m.strip()]
    value = account.get("models")
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


def account_to_target(account: dict[str, Any], model: str = "",
                      protocol_override: str = "",
                      instance_id: int | None = None) -> dict[str, Any]:
    """Build target fields for one account (``ok`` False carries the reason)."""
    creds = extract_upstream_credentials(account)
    platform = str(account.get("platform") or "").lower()
    models = account_models(account)
    chosen_model = model or (models[0] if models else "")
    account_id = str(account.get("id") or "")
    name = str(account.get("name") or f"account-{account_id}")

    if creds["missing"]:
        return {"ok": False, "account_id": account_id, "name": name,
                "reason": creds["missing"], "models": models}
    if not chosen_model:
        return {"ok": False, "account_id": account_id, "name": name,
                "reason": "账户未声明模型清单，请用 --model 指定要检测的模型",
                "base_url": creds["base_url"], "models": []}

    return {
        "ok": True,
        "account_id": account_id,
        "name": f"{name}:{chosen_model}",
        "protocol": protocol_for(creds["base_url"], platform, protocol_override),
        "base_url": creds["base_url"],
        "api_key": creds["api_key"],           # used to build the target only
        "model": chosen_model,
        "declared_model": chosen_model,
        "models": models,
        "instance_id": instance_id,
        "extra": {
            "source": "panel-account",
            "account_id": account_id,
            "platform": platform,
            "account_type": account.get("type") or "",
            "account_status": account.get("status"),
            "credential_sources": {"base_url": creds["base_source"],
                                   "key": creds["key_source"]},
            "upstream_direct": True,
        },
    }


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"
