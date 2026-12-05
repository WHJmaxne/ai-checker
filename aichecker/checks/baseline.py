"""Baseline capture/compare for distribution fingerprints.

A baseline is a value→count distribution collected from a *known-good*
endpoint (e.g. the official API) for one forced-choice probe.  Later runs
against reseller channels compare their distribution to the baseline with
Jensen–Shannon divergence.

Baselines live in the user bank layer (``data/banks/distribution.yaml``,
``baselines`` map) so they are version-controlled by the operator, not the
package.
"""
from __future__ import annotations

import math
from typing import Any

from ..probes.banks import load_bank, save_user_bank


def baseline_key(probe_id: str, model: str) -> str:
    return f"{probe_id}@{model.strip().lower()}"


def load_baselines() -> dict[str, Any]:
    bank = load_bank("distribution")
    baselines = bank.get("baselines")
    return baselines if isinstance(baselines, dict) else {}


def save_baseline(probe_id: str, model: str, counts: dict[str, int],
                  meta: dict[str, Any] | None = None) -> dict[str, Any]:
    key = baseline_key(probe_id, model)
    user = load_bank("distribution").get("baselines") or {}
    user = dict(user)
    total = sum(counts.values()) or 1
    user[key] = {
        "probe_id": probe_id,
        "model": model,
        "n": total,
        "counts": counts,
        "proportions": {k: round(v / total, 6) for k, v in counts.items()},
        "meta": meta or {},
    }
    save_user_bank("distribution", {"baselines": user})
    return user[key]


def _js_divergence(p: dict[str, float], q: dict[str, float]) -> float:
    keys = set(p) | set(q)
    midpoint = {k: (p.get(k, 0.0) + q.get(k, 0.0)) / 2 for k in keys}

    def kl(a: dict[str, float]) -> float:
        total = 0.0
        for key in keys:
            ak = a.get(key, 0.0)
            mk = midpoint[key]
            if ak > 0 and mk > 0:
                total += ak * math.log(ak / mk)
        return total

    return 0.5 * kl(p) + 0.5 * kl(q)


def compare_to_baseline(probe_id: str, model: str,
                        counts: dict[str, int]) -> dict[str, Any] | None:
    baselines = load_baselines()
    key = baseline_key(probe_id, model)
    baseline = baselines.get(key)
    if not isinstance(baseline, dict):
        # try family-level fallback (model name before any version suffix)
        for cand_key, cand in baselines.items():
            if not isinstance(cand, dict):
                continue
            if cand.get("probe_id") != probe_id:
                continue
            if str(cand.get("model", "")).lower() in model.lower() or \
               model.lower() in str(cand.get("model", "")).lower():
                baseline = cand
                key = cand_key
                break
    if not isinstance(baseline, dict):
        return None
    total = sum(counts.values()) or 1
    observed = {k: v / total for k, v in counts.items()}
    reference = baseline.get("proportions") or {}
    if not reference:
        return None
    js = _js_divergence(observed, {k: float(v) for k, v in reference.items()})
    # cosine similarity on the shared value space (hlwy-ai-checker style)
    keys = set(observed) | set(reference)
    dot = sum(observed.get(k, 0.0) * float(reference.get(k, 0.0)) for k in keys)
    norm_a = math.sqrt(sum(observed.get(k, 0.0) ** 2 for k in keys))
    norm_b = math.sqrt(sum(float(reference.get(k, 0.0)) ** 2 for k in keys))
    cosine = dot / (norm_a * norm_b) if norm_a and norm_b else 0.0
    return {
        "baseline_key": key,
        "baseline_n": baseline.get("n"),
        "js_divergence": round(js, 6),
        "similarity": round(cosine * math.exp(-js), 6),
        "reference_top": sorted(reference.items(), key=lambda kv: -kv[1])[:5],
        "observed_top": sorted(observed.items(), key=lambda kv: -kv[1])[:5],
    }


_DEGENERATE_VALUES = {"<none>", "<empty>", "<error", "<above>", "<below>", "<other>"}


def is_substantive(probe: dict[str, Any], value: str) -> bool:
    """True when a sampled value is an on-format answer for this probe.

    Rationale: an off-format *repeated* answer (a refusal, "OK", an empty
    response) must never be reported as evidence of response caching or
    transcription — the model may simply not follow the requested format.
    Only on-format repetitions are treated as strong evidence.
    """
    if not value or value in _DEGENERATE_VALUES:
        return False
    if value.startswith("<"):
        return False
    mode = str(probe.get("mode") or "categorical")
    lowered = value.strip().lower()
    if any(marker in lowered for marker in ("cannot", "can't", "无法", "抱歉", "sorry",
                                            "unable", "拒绝")):
        return False
    if mode == "numeric":
        import re as _re
        return bool(_re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()))
    if mode == "categorical" and probe.get("choices"):
        choices = {str(c).lower() for c in probe["choices"]}
        return lowered in choices
    return len(value.strip()) <= 24


def extract_value(probe: dict[str, Any], text: str) -> str:
    """Reduce a free-form answer to the discrete value used for the histogram."""
    import re
    text = (text or "").strip()
    mode = str(probe.get("mode") or "categorical")
    if mode == "numeric":
        numbers = re.findall(r"\d+(?:\.\d+)?", text.replace(",", ""))
        if not numbers:
            return "<none>"
        first = numbers[0]
        if probe.get("use_first_digit"):
            return first[0]
        low, high = probe.get("value_range") or [None, None]
        try:
            value = float(first)
            if low is not None and value < float(low):
                return "<below>"
            if high is not None and value > float(high):
                return "<above>"
        except Exception:
            return "<none>"
        return str(int(float(first))) if float(first).is_integer() else first
    if mode == "categorical" and probe.get("choices"):
        lowered = text.lower()
        for choice in probe["choices"]:
            if str(choice).lower() in lowered:
                return str(choice)
        if len(text) <= 12 and text:
            return text.lower()
        return "<other>"
    # default: collapse whitespace, take short answers as-is
    compact = re.sub(r"\s+", " ", text)
    return compact[:16] if compact else "<empty>"
