"""Comparable input usage without changing the provider's original counters."""
from __future__ import annotations

import math
from typing import Any

from ..models import Protocol


def token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or int(value) != value:
        return None
    return int(value)


def full_input_tokens(prompt: Any, read: Any, creation: Any,
                      protocol: Protocol | str) -> tuple[int | None, str]:
    """Anthropic input excludes cache; OpenAI prompt already includes it."""
    prompt_count = token_count(prompt)
    if prompt_count is None:
        return None, "input_counter_missing"
    if protocol == Protocol.ANTHROPIC_MESSAGES:
        read_count, write_count = token_count(read), token_count(creation)
        if read_count is None or write_count is None:
            return None, "anthropic_cache_counters_incomplete"
        return prompt_count + read_count + write_count, "input_plus_explicit_cache"
    if protocol == Protocol.OPENAI_CHAT:
        return prompt_count, "prompt_tokens_total"
    return None, "protocol_unknown"


def reported_input(usage: Any, protocol: Protocol | str) -> tuple[int | None, str]:
    if usage is None:
        return None, "unknown"
    return full_input_tokens(usage.prompt_tokens, usage.cache_read_tokens,
                             usage.cache_creation_tokens, protocol)
