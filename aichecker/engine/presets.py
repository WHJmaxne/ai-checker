"""Stable run presets shared by the API, CLI and engine.

The default suite is deliberately small: it covers what a relay audit actually
decides on — model fingerprinting, token/cache/system-prompt injection and
capability. Everything else stays runnable on demand through the
``full`` preset so a run does not spend hundreds of requests on checks that
cannot change the verdict.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

# The focused default: five checks, each answering one question.
DEFAULT_SUITE: tuple[str, ...] = (
    "fingerprint",   # 模型行为指纹：是不是它声明的模型
    "injection",     # 提示与 system prompt 注入：有没有被塞私货
    "token_audit",   # token 注入：输入/输出虚增、恒定隐藏开销、流式计费不一致
    "cache",         # 缓存注入：缓存读写是否真实连续
    "iq",            # 基础能力：确定性能力验证
)
# The three cost-related checks a patrol run re-verifies on a schedule.
COST_PATROL_SUITE: tuple[str, ...] = ("injection", "token_audit", "cache")
LEGACY_QUICK_SUITE: tuple[str, ...] = ("fingerprint", "injection", "token_audit", "iq")
# Every registered check, for deep investigations only.
FULL_SUITE: tuple[str, ...] = (
    "fingerprint", "identity", "iq", "dilution", "injection", "token_audit",
    "consistency", "protocol_attestation", "context_integrity",
    "reasoning", "cache", "tools", "web", "knowledge", "token_inflation",
    "thinking", "deepseek_official", "kimi_kvv", "vision", "pelican",
)

DEFAULT_MAX_REQUESTS = 80
PATROL_MAX_REQUESTS = 60
FULL_MAX_REQUESTS = 200

# Keep this JSON-safe: the web API can return get_presets() without adapting it.
RUN_PRESETS: list[dict[str, Any]] = [
    {
        "id": "core",
        "title": "核心检测（5 项）",
        "description": "指纹、提示/system prompt 注入、token 注入、缓存注入与基础能力。",
        "suite": list(DEFAULT_SUITE),
        "options": {"max_requests": DEFAULT_MAX_REQUESTS},
    },
    {
        "id": "cost-patrol",
        "title": "计费巡检（3 项）",
        "description": "核验提示注入、token 与缓存计量三项；适合定时巡检，不包含账单对账。",
        "suite": list(COST_PATROL_SUITE),
        "options": {"max_requests": PATROL_MAX_REQUESTS},
    },
    {
        "id": "legacy-quick",
        "title": "快速旧版检测",
        "description": "保留旧版的指纹、注入、token 审计与 IQ 快速检查。",
        "suite": list(LEGACY_QUICK_SUITE),
        "options": {"max_requests": DEFAULT_MAX_REQUESTS},
    },
    {
        "id": "full",
        "title": "全量检测（20 项）",
        "description": "包含厂商专项、协议取证、上下文完整性等全部检测项；耗时长、请求多。",
        "suite": list(FULL_SUITE),
        "options": {"max_requests": FULL_MAX_REQUESTS},
    },
]


def get_presets() -> list[dict[str, Any]]:
    """Return a JSON-safe copy of the public run preset catalog."""
    return deepcopy(RUN_PRESETS)


__all__ = [
    "DEFAULT_SUITE", "COST_PATROL_SUITE", "LEGACY_QUICK_SUITE", "FULL_SUITE",
    "DEFAULT_MAX_REQUESTS", "PATROL_MAX_REQUESTS", "FULL_MAX_REQUESTS",
    "RUN_PRESETS", "get_presets",
]
