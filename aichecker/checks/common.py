"""Shared statistics and probe helpers used by several checks."""
from __future__ import annotations

import math
import random
import re
from typing import Any, Sequence

from ..models import ChatMessage, ProbeRequest, ProbeResponse
from .base import CheckContext


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------
def wilson_ci(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    if n <= 0:
        return (0.0, 1.0)
    p = successes / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - margin), min(1.0, center + margin))


def chi_square_uniform(counts: Sequence[int]) -> tuple[float, float]:
    """Chi-square statistic and p-value (df = k-1) against a uniform model."""
    total = sum(counts)
    k = len(counts)
    if total == 0 or k < 2:
        return (0.0, 1.0)
    expected = total / k
    stat = sum((c - expected) ** 2 / expected for c in counts)
    return (stat, chi_square_p(stat, k - 1))


def chi_square_p(stat: float, df: int) -> float:
    """Upper-tail p-value for chi-square with integer df (regularized gamma)."""
    if df <= 0:
        return 1.0
    if stat <= 0:
        return 1.0
    # For even df the gamma Q function has a closed form.
    if df % 2 == 0:
        k = df // 2
        term = 1.0
        total = 0.0
        for i in range(k):
            if i > 0:
                term *= (stat / 2) / i
            total += term
        return min(1.0, math.exp(-stat / 2) * total)
    # odd df: use erfc-based series (Numerical Recipes style approximation)
    return _chi2_odd_p(stat, df)


def _chi2_odd_p(stat: float, df: int) -> float:
    x = stat / 2
    a = df / 2
    if x < a + 1:
        term = 1.0 / a
        total = term
        for n in range(1, 200):
            term *= x / (a + n)
            total += term
            if term < 1e-12 * total:
                break
        return max(0.0, 1.0 - total * math.exp(-x + a * math.log(x) - math.lgamma(a)))
    # continued fraction for Q(a, x)
    tiny = 1e-300
    b = x + 1 - a
    c = 1 / tiny
    d = 1 / b if b != 0 else 1 / tiny
    h = d
    for i in range(1, 200):
        an = -i * (i - a)
        b += 2
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1 / d
        delta = d * c
        h *= delta
        if abs(delta - 1) < 1e-10:
            break
    q = math.exp(-x + a * math.log(x) - math.lgamma(a)) * h
    return min(1.0, max(0.0, q))


def sprt_binomial(observed: int, n: int, p0: float, p1: float,
                  alpha: float = 0.05, beta: float = 0.20) -> str:
    """Sequential probability ratio test for a binomial rate.

    Returns 'accept_h0' (rate >= p0), 'accept_h1' (rate <= p1), or 'continue'.
    p0 must be > p1 (h0 = healthy accuracy floor, h1 = degraded).
    """
    if n <= 0:
        return "continue"
    if p0 <= p1:
        p0, p1 = max(p0, p1), min(p0, p1)
    p0 = min(0.999, max(0.001, p0))
    p1 = min(p0 - 0.001, max(0.0005, p1))
    llr = 0.0
    for _ in range(observed):
        llr += math.log(p1 / p0)
    for _ in range(n - observed):
        llr += math.log((1 - p1) / (1 - p0))
    # Wald boundaries: LR = P(data|H1)/P(data|H0)
    upper_h1 = math.log((1 - beta) / alpha)   # >= -> accept h1 (degraded)
    lower_h0 = math.log(beta / (1 - alpha))   # <= -> accept h0 (healthy)
    if llr >= upper_h1:
        return "accept_h1"
    if llr <= lower_h0:
        return "accept_h0"
    return "continue"


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def stdev(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))


def entropy_from_logprobs(top: list[dict[str, Any]]) -> float:
    """Shannon entropy (nats) from a top_logprobs list."""
    probs = []
    for item in top or []:
        lp = item.get("logprob")
        if isinstance(lp, (int, float)):
            probs.append(math.exp(lp))
    total = sum(probs)
    if total <= 0:
        return 0.0
    ent = 0.0
    for p in probs:
        p = p / total
        if p > 0:
            ent -= p * math.log(p)
    return ent


# --------------------------------------------------------------------------
# probe helpers
# --------------------------------------------------------------------------
def extract_self_reported_names(text: str) -> list[str]:
    """Pull model/company identifiers out of a self-description."""
    if not text:
        return []
    patterns = [
        r"\b(gpt-?[0-9][0-9a-z.\-]*)", r"\b(chatgpt)\b", r"\b(openai)\b",
        r"\b(claude[ \-]?[0-9a-z.\-]*)", r"\b(anthropic)\b",
        r"\b(gemini[ \-]?[0-9a-z.\-]*)", r"\b(google\s+deepmind)\b", r"\b(google)\b",
        r"\b(grok[ \-]?[0-9a-z.\-]*)", r"\b(xai|x\.ai)\b",
        r"\b(deepseek[ \-]?[a-z0-9.\-]*)", r"\b(qwen[0-9a-z.\-]*)", r"\b(tongyi|通义)\b",
        r"\b(glm[ \-]?[0-9a-z.\-]*)", r"\b(chatglm)\b", r"\b(zhipu|智谱)\b",
        r"\b(kimi|moonshot)\b", r"\b(llama[ \-]?[0-9a-z.\-]*)", r"\b(meta)\b",
        r"\b(mistral[ \-]?[a-z0-9.\-]*)", r"\b(mixtral)\b",
        r"\b(ernie|文心)\b", r"\b(baidu|百度)\b", r"\b(doubao|豆包)\b", r"\b(minimax|abab)\b",
        r"\b(hunyuan|混元)\b", r"\b(spark|星火)\b", r"\b(step[ \-][0-9a-z.\-]*)",
        r"(深度求索)", r"(阿里云)", r"(字节跳动|bytedance)", r"(月之暗面)",
    ]
    found: list[str] = []
    low = text.lower()
    for pattern in patterns:
        for m in re.findall(pattern, low, re.IGNORECASE):
            token = m if isinstance(m, str) else m[0]
            if token and token not in found:
                found.append(token)
    return found


async def tokenizer_identity_probe(ctx: CheckContext, *, text_len_tokens: int = 700,
                                   samples: int = 2) -> dict[str, Any]:
    """Measure reported prompt tokens against an exactly-known local count.

    Uses a fixed random-but-reproducible text (seeded by the context RNG so
    the panel cannot precompute a mapping) and compares
    ``usage.prompt_tokens`` with the client-side exact/estimate count.
    Returns a structured measurement dict.
    """
    from ..probes.tokenizers import count_messages

    model = ctx.spec.model
    ratios: list[float] = []
    details: list[dict[str, Any]] = []
    for i in range(samples):
        # Build a token-dense payload: unique hex words, no whitespace tricks.
        words = [f"{ctx.rng.randrange(16**6):06x}" for _ in range(text_len_tokens)]
        body = " ".join(words)
        messages = [{"role": "user", "content": f"Reply with the single word: ok\n\n{body}"}]
        local, method = count_messages(model, messages)
        resp = await ctx.chat(ProbeRequest(
            model=model, messages=[ChatMessage(role="user", content=messages[0]["content"])],
            temperature=0.0, max_tokens=4, purpose="tokenizer_identity",
            tags={"sample": i},
        ), est_tokens=local)
        reported = resp.usage.prompt_tokens if resp.usage else None
        entry = {
            "sample": i,
            "local_tokens": local,
            "local_method": method,
            "reported_prompt_tokens": reported,
            "ok": resp.ok,
            "error": resp.error,
        }
        if reported and local:
            ratio = reported / local
            ratios.append(ratio)
            entry["ratio"] = round(ratio, 4)
            entry["delta"] = reported - local
        details.append(entry)
    avg_ratio = mean(ratios) if ratios else None
    return {
        "samples": details,
        "avg_ratio": round(avg_ratio, 4) if avg_ratio is not None else None,
        "avg_delta": round(mean([d.get("delta", 0) for d in details if "delta" in d]), 1)
        if ratios else None,
        "available": bool(ratios),
    }


async def repeated_sampling(ctx: CheckContext, prompt: str, n: int = 40,
                            choices: Sequence[str] | None = None,
                            temperature: float = 1.0,
                            max_tokens: int = 12,
                            system: str | None = None) -> dict[str, Any]:
    """Sample one prompt n times; return the outcome distribution.

    Used for distribution-bias tests (model substitution signatures) and
    response-cache detection (identical outputs at temperature>0).
    """
    outputs: list[str] = []
    for i in range(n):
        messages = []
        if system:
            messages.append(ChatMessage(role="system", content=system))
        messages.append(ChatMessage(role="user", content=prompt))
        resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model, messages=messages, temperature=temperature,
            max_tokens=max_tokens, purpose="distribution_sample", tags={"i": i},
        ), est_tokens=64)
        if resp.ok:
            outputs.append((resp.text or "").strip())
        else:
            outputs.append(f"<error:{resp.error_kind}>")
    norm = [re.sub(r"\s+", " ", o).strip().lower() for o in outputs]
    counts: dict[str, int] = {}
    for item in norm:
        counts[item] = counts.get(item, 0) + 1
    distinct = len({o for o in norm if not o.startswith("<error")})
    return {
        "outputs": outputs,
        "counts": counts,
        "distinct": distinct,
        "n": n,
        "top": max(counts.items(), key=lambda kv: kv[1]) if counts else ("", 0),
        "identical_all": distinct == 1 and n > 1,
    }


async def latency_profile(ctx: CheckContext, samples: int = 3,
                          prompt: str = "Write a sequence of numbers from 1 to 120 separated by spaces. Output numbers only.",
                          max_tokens: int = 400) -> dict[str, Any]:
    """Measure TTFT and output throughput; a coarse hardware/model signature."""
    ttfts: list[int] = []
    rates: list[float] = []
    latencies: list[int] = []
    for _ in range(samples):
        resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content=prompt)],
            temperature=0.0, max_tokens=max_tokens, purpose="latency_profile",
        ))
        if not resp.ok:
            continue
        latencies.append(resp.latency_ms)
        if resp.ttft_ms is not None:
            ttfts.append(resp.ttft_ms)
        completion = resp.usage.completion_tokens if resp.usage else None
        if completion and resp.latency_ms > 0:
            rates.append(completion / (resp.latency_ms / 1000.0))
    return {
        "ttft_ms_avg": int(mean(ttfts)) if ttfts else None,
        "tokens_per_sec_avg": round(mean(rates), 2) if rates else None,
        "latency_ms_avg": int(mean(latencies)) if latencies else None,
        "samples": len(latencies),
    }


def similarity(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    return SequenceMatcher(None, normalize_text(a), normalize_text(b)).ratio()


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def random_word(ctx: CheckContext, syllables: int = 6) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    return "".join(ctx.rng.choice(alphabet) for _ in range(syllables))
