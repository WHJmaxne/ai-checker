"""Client-side token counting.

For OpenAI-family models tiktoken provides exact counts (this is the
foundation of token-inflation detection: a relay that serves a *different*
tokenizer family produces systematically different counts than tiktoken).

For other families we use calibrated heuristics. The point is not perfect
accuracy but a stable, model-independent baseline whose systematic deviation
is detectable.
"""
from __future__ import annotations

import functools
import re
from typing import Any

_CJK = re.compile(
    r"[\u1100-\u11ff\u2e80-\u2fdf\u3040-\u30ff\u3100-\u312f\u3130-\u318f"
    r"\u31a0-\u31bf\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)
_WORD = re.compile(r"[A-Za-z0-9_]+")
_PUNCT = re.compile(r"[^\sA-Za-z0-9_\u4e00-\u9fff]")


@functools.lru_cache(maxsize=32)
def _tiktoken_encoding(name: str) -> Any:
    try:
        import tiktoken  # type: ignore
    except Exception:
        return None
    try:
        return tiktoken.get_encoding(name)
    except Exception:
        try:
            return tiktoken.encoding_for_model(name)
        except Exception:
            return None


_OPENAI_FAMILY_HINTS = (
    "gpt-", "o1", "o3", "o4", "chatgpt", "text-embedding", "davinci", "gpt3", "gpt4",
)


def family_of(model: str) -> str:
    m = (model or "").lower()
    if any(h in m for h in _OPENAI_FAMILY_HINTS):
        return "openai"
    if "claude" in m:
        return "anthropic"
    if "gemini" in m or "gemma" in m or m.startswith("learnlm") or "palm" in m:
        return "google"
    if m.startswith("grok") or "grok-" in m:
        return "xai"
    if "deepseek" in m:
        return "deepseek"
    if "qwen" in m or "qwq" in m or "tongyi" in m:
        return "qwen"
    if "glm" in m or "chatglm" in m:
        return "zhipu"
    if "moonshot" in m or "kimi" in m:
        return "moonshot"
    if "ernie" in m or "wenxin" in m:
        return "baidu"
    if "minimax" in m or "abab" in m:
        return "minimax"
    if "llama" in m or "mixtral" in m or "mistral" in m or "command-r" in m:
        return "meta/mistral"
    if "step-" in m:
        return "stepfun"
    if "hunyuan" in m:
        return "tencent"
    if "doubao" in m or "seed" in m:
        return "bytedance"
    if "spark" in m:
        return "iflytek"
    return "unknown"


def tiktoken_encoding_name(model: str) -> str:
    """Best-effort mapping from model name to a tiktoken encoding."""
    m = (model or "").lower()
    if any(h in m for h in ("gpt-4o", "gpt-4.1", "gpt-4.5", "gpt-5", "o1", "o3", "o4", "chatgpt-4o")):
        return "o200k_base"
    if any(h in m for h in ("gpt-4-32k", "gpt-4", "gpt-3.5", "gpt-35", "text-davinci", "davinci")):
        return "cl100k_base"
    return "o200k_base"


def count_tokens(model: str, text: str, *, role_overhead: int = 0) -> int | None:
    """Exact count when a tokenizer is available, else None."""
    if not text:
        return role_overhead or 0
    fam = family_of(model)
    if fam == "openai":
        enc = _tiktoken_encoding(tiktoken_encoding_name(model))
        if enc is not None:
            try:
                return len(enc.encode(text, disallowed_special=())) + role_overhead
            except Exception:
                return None
    return None


def estimate_tokens(text: str, *, cjk_weight: float = 1.05, latin_divisor: float = 3.9) -> int:
    """Heuristic estimator calibrated for mixed CN/EN text.

    CJK codepoints are ~1 token each for most modern tokenizers (~0.7-1.5
    depending on family); latin text averages ~3.9 chars per token.
    """
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    rest = len(text) - cjk
    return max(1, int(round(cjk * cjk_weight + rest / latin_divisor)))


def count_or_estimate(model: str, text: str) -> tuple[int, str]:
    """Returns (count, method) where method is 'exact' | 'estimate'."""
    exact = count_tokens(model, text)
    if exact is not None:
        return exact, "exact"
    if family_of(model) == "deepseek":
        # Chanshui's MIT-licensed public checker uses this coarse character
        # conversion as a reference; it is not a substitute for a tokenizer.
        return estimate_tokens(text, cjk_weight=0.6, latin_divisor=1 / 0.3), "estimate"
    return estimate_tokens(text), "estimate"


def count_messages(model: str, messages: list[dict[str, str]]) -> tuple[int, str]:
    """Approximate prompt token count for a chat request.

    OpenAI chat framing adds ~3 tokens per message + 3 for the reply primer
    (documented for older models; modern models are close).
    """
    total = 0
    method = "estimate"
    for msg in messages:
        content = msg.get("content") or ""
        text = f"{msg.get('role', 'user')}\n{content}"
        count, m = count_or_estimate(model, text)
        if m == "exact":
            method = "exact"
        total += count + 3
    return total + 3, method
