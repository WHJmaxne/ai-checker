from __future__ import annotations

from typing import Any


def section_points(check_id: str, raw: dict[str, Any], status: str,
                   model: str) -> tuple[int, int, bool, bool]:
    """Return source-style points/max/applicable/known for the total composer."""
    metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    if status == "skipped":
        return 0, 0, False, False

    if check_id == "fingerprint":
        if metrics.get("numeric_attribution") is True:
            family = str(metrics.get("family") or "unknown").casefold()
            top_model = str(metrics.get("top_model") or "")
            top_probability = metrics.get("top_prob")
            used = metrics.get("used_outputs")
            if not isinstance(used, int) or used < 3 or family in {"", "unknown"}:
                return 0, 10, True, False
            # Chanshui only deducts for a near-certain numeric attribution to a
            # different family/model line. Similarity scores below that bar do
            # not count against the channel.
            low_confidence = metrics.get("low_confidence") is True
            confirmed_mismatch = (
                not low_confidence
                and isinstance(top_probability, (int, float)) and top_probability >= 0.999
                and not _fingerprint_match(model, family, top_model)
            )
            return (0 if confirmed_mismatch else 10), 10, True, True
        return (10, 10, True, True) if status not in {"error", "inconclusive"} else (0, 10, True, False)

    if check_id == "injection":
        reference = metrics.get("reference_injection")
        reference = reference if isinstance(reference, dict) else {}
        score = reference.get("score")
        reliable = reference.get("reliable") is True
        if reliable and _number(score):
            return max(0, min(10, int(score))), 10, True, True
        return 0, 10, False, False

    if check_id == "iq":
        score = metrics.get("score")
        maximum = metrics.get("max_score") or 100
        if _number(score) and _number(maximum) and maximum > 0:
            return max(0, min(int(maximum), int(round(score)))), int(maximum), True, True
        if _number(raw.get("score")):
            return max(0, min(100, int(round(raw["score"])))), 100, True, True
        return 0, 100, True, False

    if check_id == "vision":
        if metrics.get("unsupported_image_input") is True:
            return 0, 100, False, False
        score = metrics.get("score")
        maximum = metrics.get("max_score", metrics.get("max", 100))
        if _number(score) and _number(maximum) and maximum > 0:
            return max(0, min(int(maximum), int(round(score)))), int(maximum), True, True
        return 0, 100, True, False

    if check_id == "thinking":
        if status == "skipped":
            return 0, 0, False, False
        score, maximum = metrics.get("score"), metrics.get("max_score", 5)
        if _number(score) and _number(maximum) and maximum > 0:
            return max(0, min(int(maximum), int(round(score)))), int(maximum), True, True
        return 0, 5, True, False

    if check_id == "web":
        if metrics.get("availability") == "unknown_no_standardized_browsing_interface" or status == "skipped":
            return 0, 0, False, False
        return _bool_points(status)

    if check_id == "cache":
        continuity = str(metrics.get("continuity") or "unknown")
        if continuity in {"unknown", "read_only_observed", "partial"}:
            return 0, 1, True, False
        return (1 if continuity == "confirmed" else 0), 1, True, True

    if check_id == "tools":
        if status in {"inconclusive", "error"}:
            return 0, 1, True, False
        return (1 if status == "pass" else 0), 1, True, True

    if check_id in {"deepseek_official", "kimi_kvv"}:
        checks = metrics.get("checks") if isinstance(metrics.get("checks"), dict) else {}
        points = maximum = 0
        passing = "official" if check_id == "deepseek_official" else "verified"
        for item in checks.values():
            if not isinstance(item, dict) or item.get("skipped") or item.get("soft"):
                continue
            evidence = str(item.get("evidence_strength") or "").lower()
            if evidence == "soft" or item.get("verdict") == "unknown":
                continue
            maximum += 1
            if item.get("verdict") == passing:
                points += 1
        if maximum == 0:
            return 0, 0, False, False
        return points, maximum, True, True

    return 0, 0, False, False


def _fingerprint_match(requested: str, family: str, top_model: str) -> bool:
    claimed = _canonical_model(requested)
    actual = _canonical_model(top_model)
    expected_family = _model_family(requested)
    observed_family = str(family or "").casefold()
    if expected_family and observed_family and observed_family != "unknown" and expected_family != observed_family:
        return False
    line = lambda value: next((name for name in ("opus", "sonnet", "haiku")
                               if name in value.lower()), "")
    expected_line, actual_line = line(requested), line(top_model)
    if expected_line and actual_line and expected_line != actual_line:
        return False
    if not claimed or not actual or claimed == actual:
        return True
    if claimed == "deepseekv41flash" and actual.startswith("deepseekv41flash"):
        return True
    if expected_family == "claude":
        suffix = actual[len(claimed):] if actual.startswith(claimed) else (
            claimed[len(actual):] if claimed.startswith(actual) else "")
        if len(suffix) == 8 and suffix.isdigit() and suffix.startswith("20"):
            return True
    return False


def _canonical_model(model: str) -> str:
    value = str(model or "").strip().lower().rsplit("/", 1)[-1]
    return "".join(char for char in value if char.isascii() and char.isalnum())


def _bool_points(status: str) -> tuple[int, int, bool, bool]:
    if status in {"inconclusive", "error"}:
        return 0, 1, True, False
    return (1 if status == "pass" else 0), 1, True, True


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _model_family(model: str) -> str:
    value = model.rsplit("/", 1)[-1].lower().strip()
    for prefix, family in (
        ("claude", "claude"), ("gpt", "gpt"), ("o1", "gpt"), ("o3", "gpt"),
        ("o4", "gpt"), ("gemini", "gemini"), ("deepseek", "deepseek"),
        ("grok", "grok"), ("kimi", "kimi"), ("moonshot", "kimi"),
        ("glm", "glm"),
    ):
        if value.startswith(prefix):
            return family
    return ""


__all__ = ["section_points"]
