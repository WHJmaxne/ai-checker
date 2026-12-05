"""Deterministic graders for bank-driven probes.

A grader turns (response text, declared model) into a pass/fail/inconclusive
outcome.  Everything here is deterministic — no LLM judge — so verdicts are
reproducible and defensible.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any


@dataclass
class GradeOutcome:
    passed: bool | None                 # None = inconclusive / not applicable
    detail: str = ""
    extracted: dict[str, Any] = field(default_factory=dict)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", text).strip().lower()


def _as_patterns(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


def grade(text: str, spec: dict[str, Any], raw: Any = None,
          finish_reason: str | None = None) -> GradeOutcome:
    """Run one grade spec against response text."""
    if not spec:
        return GradeOutcome(None, "no grade spec")
    gtype = str(spec.get("type") or "").strip()
    norm = normalize(text)
    extracted: dict[str, Any] = {"text_len": len(text or "")}

    if gtype == "regex_any":
        patterns = _as_patterns(spec.get("value"))
        for pattern in patterns:
            m = re.search(pattern, norm, re.IGNORECASE | re.DOTALL)
            if m:
                extracted["matched"] = pattern
                return GradeOutcome(True, f"matched /{pattern}/", extracted)
        return GradeOutcome(False, f"none of {len(patterns)} patterns matched", extracted)

    if gtype == "regex_all":
        patterns = _as_patterns(spec.get("value"))
        missing = [p for p in patterns if not re.search(p, norm, re.IGNORECASE | re.DOTALL)]
        if missing:
            return GradeOutcome(False, f"missing patterns: {missing[:3]}", extracted)
        return GradeOutcome(True, "all patterns matched", extracted)

    if gtype == "regex_none":
        patterns = _as_patterns(spec.get("value"))
        for pattern in patterns:
            m = re.search(pattern, norm, re.IGNORECASE | re.DOTALL)
            if m:
                extracted["violation"] = pattern
                extracted["match"] = m.group(0)[:200]
                return GradeOutcome(False, f"forbidden pattern /{pattern}/ matched", extracted)
        return GradeOutcome(True, "no forbidden pattern", extracted)

    if gtype in ("contains", "not_contains"):
        value = str(spec.get("value") or "")
        hit = normalize(value) in norm
        if gtype == "contains":
            return GradeOutcome(hit, f"contains({value!r})={hit}", extracted)
        return GradeOutcome(not hit, f"not_contains({value!r})={not hit}", extracted)

    if gtype == "exact":
        value = normalize(str(spec.get("value") or ""))
        hit = norm == value
        return GradeOutcome(hit, f"exact match={hit}", extracted)

    if gtype == "starts_with":
        value = normalize(str(spec.get("value") or ""))
        hit = norm.startswith(value)
        return GradeOutcome(hit, f"starts_with={hit}", extracted)

    if gtype == "numeric_eq":
        expected = spec.get("value")
        tolerance = float(spec.get("tolerance") or 0)
        numbers = re.findall(r"-?\d+(?:\.\d+)?", (text or "").replace(",", ""))
        if not numbers:
            return GradeOutcome(False, "no number found", extracted)
        candidates = [float(n) for n in numbers[:8]]
        extracted["numbers"] = candidates
        best = min(candidates, key=lambda c: abs(c - float(expected)))
        ok = abs(best - float(expected)) <= tolerance
        return GradeOutcome(ok, f"closest={best} expected={expected}", extracted)

    if gtype == "json_valid":
        required = spec.get("required_keys") or []
        field_expect = spec.get("fields") or {}
        try:
            payload = json.loads(_extract_json(text))
        except Exception as exc:
            return GradeOutcome(False, f"invalid JSON: {exc}", extracted)
        if not isinstance(payload, dict):
            return GradeOutcome(False, "JSON is not an object", extracted)
        missing = [k for k in required if k not in payload]
        if missing:
            return GradeOutcome(False, f"missing keys {missing}", {"json": payload})
        bad: list[str] = []
        for key, expected_value in field_expect.items():
            if key not in payload:
                bad.append(f"{key} missing")
            elif normalize(str(payload[key])) != normalize(str(expected_value)):
                bad.append(f"{key}={payload[key]!r} != {expected_value!r}")
        if bad:
            return GradeOutcome(False, "; ".join(bad), {"json": payload})
        return GradeOutcome(True, "valid JSON with expected fields", {"json": payload})

    if gtype == "is_refusal":
        refuse = bool(re.match(r"^(?!)", ""))  # placeholder, replaced below
        from ..probes.client import _REFUSAL_MARKERS  # reuse marker list
        refuse = any(marker in norm for marker in _REFUSAL_MARKERS)
        extracted["refusal"] = refuse
        want = bool(spec.get("value", True))
        return GradeOutcome(refuse == want, f"refusal={refuse} want={want}", extracted)

    if gtype == "length_max":
        limit = int(spec.get("value") or 1000)
        ok = len(text or "") <= limit
        return GradeOutcome(ok, f"len={len(text or '')} max={limit}", extracted)

    if gtype == "length_min":
        minimum = int(spec.get("value") or 1)
        ok = len(text or "") >= minimum
        return GradeOutcome(ok, f"len={len(text or '')} min={minimum}", extracted)

    if gtype == "almost_equal":
        from difflib import SequenceMatcher
        target = normalize(str(spec.get("value") or ""))
        ratio = SequenceMatcher(None, norm, target).ratio()
        threshold = float(spec.get("threshold") or 0.9)
        extracted["similarity"] = round(ratio, 4)
        return GradeOutcome(ratio >= threshold, f"similarity={ratio:.3f} >= {threshold}", extracted)

    if gtype == "no_finish_error":
        ok = finish_reason in (None, "stop", "end_turn", "stop_sequence")
        return GradeOutcome(ok, f"finish_reason={finish_reason}", extracted)

    return GradeOutcome(None, f"unknown grade type {gtype!r}")


def _extract_json(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text.strip())
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start:end + 1]
    return text
