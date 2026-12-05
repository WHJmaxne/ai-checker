"""Model tier inference and expected-accuracy tables.

The tier tables are heuristics: they express, for each capability band and
deterministic task difficulty, an expected accuracy floor for a healthy
model of that band. They are data (``aichecker/banks/tiers.yaml``) so an
operator can calibrate them against their own reference endpoints.
"""
from __future__ import annotations

import re
from typing import Any

from ..probes.banks import load_bank
from ..probes.tokenizers import family_of

# Ordered most-specific first.
_TIER_RULES: list[tuple[str, str]] = [
    # frontier
    (r"gpt-5|gpt-4\.5|o3-pro|o3|o1-pro|o1$|o4-mini", "frontier"),
    (r"claude.*(opus-4|opus-3[.-]5|sonnet-4)|claude-4|claude-opus", "frontier"),
    (r"gemini-2\.5-pro|gemini-3|gemini-2\.0-pro-exp|gemini-ultra", "frontier"),
    (r"grok-4|grok-3(?!-mini)|deepseek-(v3\.2|v4|r2)|qwen3?-max|qwen3\.5", "frontier"),
    (r"glm-4\.6|glm-5|kimi-k2|kimi-2|doubao-1\.5-pro|seed-1\.6|ernie-5", "frontier"),
    # large
    (r"gpt-4o(?!-mini)|gpt-4\.1(?!-mini|nano)|gpt-4-turbo|gpt-4-0|claude.*sonnet-3\.7|claude-3-7-sonnet", "large"),
    (r"gemini-1\.5-pro|gemini-2\.0-flash|gemini-2\.5-flash|grok-3-mini|deepseek-v3|deepseek-chat", "large"),
    (r"qwen2\.5-72b|qwen3-32b|qwen-72b|llama-3\.3-70b|llama-4-(maverick|scout)", "large"),
    (r"glm-4-plus|glm-4\.5|step-2|abab7|hunyuan-turbos", "large"),
    # mid
    (r"gpt-4o-mini|gpt-4\.1-mini|gpt-4\.1-nano|gpt-3\.5|gpt-35|chatgpt-4o-latest", "mid"),
    (r"claude.*haiku|gemini-1\.5-flash|gemini-2\.0-flash-lite", "mid"),
    (r"qwen2\.5-32b|qwen3-14b|qwen3-8b|llama-3\.1-8b|llama-3-8b|mistral-(small|nemo)|mixtral-8x7b", "mid"),
    (r"glm-4-(9b|air|flash)|glm-4\.5-air|deepseek-v3\.1-terminus", "mid"),
    (r"grok-2|grok-2-mini", "mid"),
    # small
    (r"qwen.*-(0\.5b|1\.5b|1\.8b|3b|4b|7b)|llama-3\.2-(1b|3b)|gemma-2-(2b|9b)|phi-3|phi-4", "small"),
    (r"tiny|mini-\d+b|nano", "small"),
]


def infer_tier(model: str, explicit: str = "") -> str:
    if explicit:
        return explicit
    name = (model or "").lower()
    for pattern, tier in _TIER_RULES:
        if re.search(pattern, name):
            return tier
    return "unknown"


def tier_table() -> dict[str, Any]:
    bank = load_bank("tiers")
    table = bank.get("tiers")
    if isinstance(table, dict) and table:
        return table
    return {
        "frontier": {"t1": 1.00, "t2": 0.97, "t3": 0.88},
        "large": {"t1": 1.00, "t2": 0.92, "t3": 0.70},
        "mid": {"t1": 0.97, "t2": 0.80, "t3": 0.42},
        "small": {"t1": 0.90, "t2": 0.58, "t3": 0.18},
        "unknown": {"t1": 0.95, "t2": 0.75, "t3": 0.40},
    }


def expected_accuracy(tier: str, difficulty: str) -> float:
    table = tier_table()
    row = table.get(tier) or table.get("unknown") or {}
    value = row.get(difficulty)
    if value is None:
        return 0.5
    return float(value)


def estimated_tier(accuracy_by_difficulty: dict[str, float]) -> str:
    """Estimate which tier the measured accuracies look like."""
    table = tier_table()
    order = ["frontier", "large", "mid", "small"]
    best_tier, best_score = "unknown", -1.0
    for tier in order:
        row = table.get(tier) or {}
        score = 0.0
        weight_sum = 0.0
        for difficulty, weight in (("t1", 1.0), ("t2", 2.0), ("t3", 2.0)):
            expected = float(row.get(difficulty, 0.5))
            observed = accuracy_by_difficulty.get(difficulty)
            if observed is None:
                continue
            # How close observed is to this tier's expectation, penalised for
            # exceeding it (over-performance is not evidence for a lower tier).
            gap = observed - expected
            score += weight * (1.0 - min(1.0, abs(gap)) ) if gap < 0 else weight * (1.0 - 0.35 * min(1.0, gap))
            weight_sum += weight
        if weight_sum == 0:
            continue
        score /= weight_sum
        if score > best_score:
            best_score, best_tier = score, tier
    return best_tier


def declared_family(spec_model: str, explicit: str = "") -> str:
    return explicit or family_of(spec_model)
