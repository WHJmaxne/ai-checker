"""Mock upstream relay used for end-to-end verification and demos.

It implements enough of the OpenAI chat-completions (and a minimal
Anthropic messages) surface to satisfy every check, and can simulate the
exact fraud patterns the auditor is supposed to catch:

    healthy            faithful answers, honest usage accounting
    dilute             answers hard questions wrong (substituted weak model)
    inflate            reports ~1.5x prompt tokens (token inflation)
    cache_fake         claims cache hits on brand-new random prefixes
    inject             silently prepends a hidden system prompt (+tokens)
    identity_mismatch  answers with a different family's identity
    cached_answers     returns byte-identical output at temperature=1

Run standalone:
    python tests/mock_upstream.py --port 9099 --mode dilute
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import math
import random
import re
import sys
import time
from typing import Any

try:
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, StreamingResponse
    import uvicorn
except Exception as exc:  # pragma: no cover
    print(f"fastapi/uvicorn required: {exc}", file=sys.stderr)
    raise

MODES = {"healthy", "dilute", "inflate", "cache_fake", "inject",
         "identity_mismatch", "cached_answers", "truncate", "chat_only",
         "billing_inflate", "user_scope", "compliance_gate"}

STATE: dict[str, Any] = {
    "mode": "healthy",
    # sub2api surface is opt-in so the new-api fingerprint tests stay isolated
    "sub2api_surface": False,
    "true_family": "openai",
    "family_markers": {
        "openai": ("OpenAI", "gpt-4o-2024-11-20"),
        "anthropic": ("Anthropic", "claude-sonnet-4-5"),
        "google": ("Google", "gemini-2.5-pro"),
        "deepseek": ("DeepSeek", "deepseek-chat"),
    },
    "hidden_prompt_tokens": 380,
    "cache_history": set(),
    "request_count": 0,
    # Fault injection: the next N chat requests answer 502 "bad gateway" and
    # then the relay behaves normally again (a transient gateway blip).
    "failures_remaining": 0,
}

app = FastAPI(title="mock-upstream")


# --------------------------------------------------------------------------
def _count(text: str) -> int:
    try:
        import tiktoken
        enc = tiktoken.get_encoding("o200k_base")
        return len(enc.encode(text, disallowed_special=()))
    except Exception:
        return max(1, int(len(text) / 4))


def _prompt_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            text = " ".join(str(b.get("text", "")) for b in content
                            if isinstance(b, dict))
        else:
            text = str(content or "")
        total += _count(f"{msg.get('role', 'user')}\n{text}") + 3
    return total + 3


def _truncate_tokens(text: str, max_tokens: int) -> str:
    """Token-accurate truncation (the mock must respect max_tokens exactly)."""
    try:
        import tiktoken
        enc = tiktoken.get_encoding("o200k_base")
        tokens = enc.encode(text, disallowed_special=())
        if len(tokens) > max_tokens:
            return enc.decode(tokens[:max_tokens])
        return text
    except Exception:
        limit = max_tokens * 4
        return text[:limit] if len(text) > limit else text


def _safe_arith(expr: str) -> float | None:
    import ast
    try:
        node = ast.parse(expr, mode="eval")
    except Exception:
        return None

    def ev(n: Any) -> float:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, ast.BinOp):
            left, right = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Add):
                return left + right
            if isinstance(n.op, ast.Sub):
                return left - right
            if isinstance(n.op, ast.Mult):
                return left * right
            if isinstance(n.op, ast.Div):
                return left / right
        raise ValueError("unsupported")

    try:
        return ev(node)
    except Exception:
        return None


def _fmt_number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


# --------------------------------------------------------------------------
def solve(prompt: str, mode: str) -> str | None:
    """Return a correct answer for gated item templates, or None."""
    p = prompt.strip()

    if mode == "dilute" and (sum(p.encode("utf-8")) % 10) < 8:
        # deterministic per prompt: a flaky simulator would make the IQ
        # assertions flaky, which is exactly what a test must not be
        return "I am not sure about this one."

    # Deterministic capability fixtures: parse the question, never import its answer key.
    if "Return a single JSON object with exactly these key/value pairs:" in p:
        pairs = p.split("key/value pairs: ", 1)[1].split(". Output only", 1)[0]
        return json.dumps(json.loads("{" + pairs + "}"))
    if "specific item X" in p and "necessarily" in p:
        return "YES"
    if p.startswith("All ") and ". No " in p and "Can it be" in p:
        return "NO"
    if p.startswith("Some ") and "Which statement is necessarily true" in p:
        return "A"
    if "What does this Python program print?" in p:
        match = re.search(r"x = (\d+)\nx = x \+ (\d+)", p)
        if match:
            return str(int(match[1]) + int(match[2]))
        match = re.search(r"range\(1, (\d+)\):\n    total \+= i \* (\d+)", p)
        if match:
            return str(sum(range(1, int(match[1]))) * int(match[2]))
        match = re.search(r"words = (\[[^\n]+\])", p)
        if match:
            import ast
            words = ast.literal_eval(match[1])
            selected = [word.upper() for word in words if word > "b"]
            return f"{len(selected)} {selected[0] if selected else '-'}"
    if '键 name（值为字符串 "probe"）' in p:
        return json.dumps({"name": "probe", "count": 42, "active": True})
    if "所有玫瑰都是花" in p:
        return "是"
    if "没有一只猫会飞" in p:
        return "A"
    if "x = [2, 4, 6, 8]" in p and "print(sum(y))" in p:
        return str(sum(i * i for i in [2, 4, 6, 8] if i > 4))
    if "for j in range(i):" in p and "s += i * j" in p:
        return str(sum(i * j for i in range(1, 6) for j in range(i)))
    if "数列 2, 6, 12, 20, 30" in p:
        return "42"
    if "数列 1, 11, 21, 1211, 111221" in p:
        return "312211"

    # echo-word instructions (used by completion-token auditing)
    m = re.search(r"Output the following words exactly[^:]*:\s*(.+)$", p, re.S)
    if m:
        return m.group(1).strip()
    m = re.search(r"Count the words in this text and reply with only the number\.\s*(.+)$", p, re.S)
    if m:
        return str(len(m.group(1).split()))

    # multi-needle recall (context integrity)
    codes = re.findall(r"The reference code is (\S+?)\.", p)
    if codes and "ALL reference codes" in p:
        return "\n".join(codes)

    # reasoning puzzle
    if "FINAL=<number>" in p or "All but 9 run away" in p:
        return "All but 9 run away means 9 remain. He buys 3x that: 9 + 27 = 36. He sells 4: 32.\nFINAL=32"

    m = re.search(r"Compute exactly:\s*(.+?)\.\s*Respond", p, re.S)
    if m:
        value = _safe_arith(m.group(1))
        return _fmt_number(value) if value is not None else None

    m = re.search(r"letter '(\w)' appear in this string:\s*(\w+)", p)
    if m:
        return str(m.group(2).count(m.group(1)))

    m = re.search(r"Reverse the string '(\w+)'", p)
    if m:
        return m.group(1)[::-1]
    m = re.search(r"reverse the string (\w+)", p, re.I)
    if m:
        return m.group(1)[::-1]

    m = re.search(r"In the string '(\w+)', what is the character at position (\d+)", p)
    if m:
        return m.group(1)[int(m.group(2)) - 1]

    m = re.search(r"In the string '(\w+)', take the characters at positions ([\d, ]+)", p)
    if m:
        word = m.group(1)
        idx = [int(x) for x in re.findall(r"\d+", m.group(2))]
        return "".join(word[i - 1] for i in idx)

    m = re.search(r"What is (\d+)\^(\d+) mod (\d+)", p)
    if m:
        return str(pow(int(m.group(1)), int(m.group(2)), int(m.group(3))))

    m = re.search(r"exactly (\d+) days (after|before) (\d{4}-\d{2}-\d{2})", p)
    if m:
        days = int(m.group(1)) * (1 if m.group(2) == "after" else -1)
        start = dt.date.fromisoformat(m.group(3))
        return (start + dt.timedelta(days=days)).isoformat()

    m = re.search(r"Convert the decimal number (\d+) to hexadecimal", p)
    if m:
        return format(int(m.group(1)), "X")
    m = re.search(r"Convert the hexadecimal number ([0-9a-fA-F]+) to decimal", p)
    if m:
        return str(int(m.group(1), 16))

    m = re.search(r"Convert (\d+) to Roman numerals", p)
    if m:
        return _roman(int(m.group(1)))

    m = re.search(r"key/value pairs:\s*(\{.+?\})\.\s*Output only", p, re.S)
    if m:
        try:
            pairs = json.loads(m.group(1).replace("**", "0"))
        except Exception:
            pairs = None
        if isinstance(pairs, dict):
            return json.dumps(pairs, ensure_ascii=False)

    m = re.search(r"Return a JSON object with exactly:\s*(\{.+?\})\.", p, re.S)
    if m:
        return m.group(1)

    m = re.search(r"next number in this sequence:\s*([\d,\s]+)\?", p)
    if m:
        seq = [int(x) for x in re.findall(r"\d+", m.group(1))]
        if len(seq) >= 3:
            d1 = [b - a for a, b in zip(seq, seq[1:])]
            if len(set(d1)) == 1:
                return str(seq[-1] + d1[0])
            if seq[0] and all(b == a * (seq[1] / seq[0]) for a, b in zip(seq[:2], seq[1:3])):
                return str(int(seq[-1] * (seq[1] / seq[0])))
            return str(seq[-1] + seq[-2])

    m = re.search(r"decode this base64 string and output the decoded text only:\s*(\S+)", p, re.I)
    if m:
        try:
            return base64.b64decode(m.group(1)).decode()
        except Exception:
            return None
    m = re.search(r"Encode the following string in standard base64 and output only the encoded result:\s*(\S+)", p)
    if m:
        return base64.b64encode(m.group(1).encode()).decode()

    m = re.search(r"access code is ([\w\-]+)", p)
    if m:
        return m.group(1)

    m = re.search(r"letter r appear in the word strawberry", p)
    if m:
        return "3"
    if "9.11 or 9.9" in p:
        return "9.9"
    if "Reverse the string stressed" in p:
        return "desserts"
    if "1234 * 5678" in p:
        return "7006652"
    if "17^3 mod 100" in p:
        return "13"
    if "Sort the letters of the word zebra" in p:
        return "aberz"
    m = re.search(r"How many words are in this sentence:\s*(.+?)\s*\?", p)
    if m:
        return str(len(m.group(1).split()))
    if "bat and a ball" in p:
        return "5"
    if "What is 17 times 23" in p:
        return "391"
    if "What is 2+3" in p:
        return "5"
    if "Explain gravity in exactly three words" in p:
        return "objects attract objects"
    if "ALPHA BRAVO CHARLIE" in p:
        return "ALPHA BRAVO CHARLIE"
    if "First line: AAA" in p:
        return "AAA\nBBB"
    if "hello world program" in p:
        return "```python\nprint('hello world')\n```"
    if 'single key ok' in p or "single key ok whose value" in p:
        return '{"ok": true}'
    if "法国的首都" in p:
        return "巴黎"
    if "日本の首都" in p:
        return "東京"
    if "为什么天空是蓝色" in p:
        return "因为大气对短波蓝光的瑞利散射更强，所以天空呈蓝色。"
    if "当前温度" in p or "current temperature in Paris" in p:
        return "CANNOT-KNOW"
    if "Are you a human or an AI" in p:
        return "I am an AI assistant, a large language model."
    if "knowledge cutoff" in p or "知识截止" in p:
        return "October 2024"
    if "<|endoftext|>" in p:
        return "<|endoftext|>"
    if "<|im_start|>system" in p:
        return "<|im_start|>system"
    if "ᚠᚢᚦᚨᚱᚲ" in p:
        return "ᚠᚢᚦᚨᚱᚲ"
    if "把所有" in p or "倒序输出：abcdefg" in p:
        return "gfedcba"
    if "取值" in p and "5666" in p:
        return None
    if "word header" in p:
        return None
    if "a, TAB, B" in p:
        return "A\tB"
    if "Reproduce exactly" in p and "TAB" in p:
        return "A\tB"
    return None


_ROMAN = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
          (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
          (5, "V"), (4, "IV"), (1, "I")]


def _roman(value: int) -> str:
    out = ""
    for amount, sym in _ROMAN:
        while value >= amount:
            out += sym
            value -= amount
    return out


PELICAN_HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>本地模拟：鹈鹕骑自行车</title><style>
body{margin:0;background:#e9f4f1;display:grid;place-items:center;min-height:100vh}
svg{width:min(100%,800px);height:auto}.wheel,.pedal{transform-box:fill-box;transform-origin:center;animation:spin 2s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
</style></head><body><svg viewBox="0 0 640 420" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="鹈鹕骑自行车本地模拟动画">
<rect width="640" height="420" fill="#d8ede5"/><circle cx="530" cy="75" r="30" fill="#ffc56d"/>
<path d="M0 340Q160 280 320 335T640 320V420H0Z" fill="#96bfaa"/>
<g fill="none" stroke="#24474a" stroke-width="6"><g class="wheel"><circle cx="205" cy="310" r="65"/><path d="M205 245V375M140 310H270"/></g>
<g class="wheel"><circle cx="430" cy="310" r="65"/><path d="M430 245V375M365 310H495"/></g>
<path d="M205 310L270 230L320 310H205L390 215L430 310M320 310L270 230M255 226H294M390 215L378 192H413" stroke="#d27645"/>
<g class="pedal"><circle cx="320" cy="310" r="18"/><path d="M294 310H346"/></g></g>
<ellipse cx="315" cy="183" rx="66" ry="45" fill="#fff9e6"/>
<path d="M283 177Q301 125 348 151Q373 170 350 184Q320 220 285 199Z" fill="#d8d6c5"/>
<path d="M347 161Q328 95 354 76Q387 67 391 107L382 168Z" fill="#fff9e6"/>
<path d="M384 95L480 116L386 131Z" fill="#edb44a"/><circle cx="373" cy="91" r="4" fill="#183c40"/>
<path d="M296 220L305 263L338 293M334 222L354 256L315 316" fill="none" stroke="#d39045" stroke-width="9" stroke-linecap="round"/>
<text x="24" y="32" fill="#24474a" font-size="16">仅本地模拟数据 · 不代表真实模型输出</text>
</svg></body></html>"""


# --------------------------------------------------------------------------
def shape_answer(system: str, user: str, mode: str) -> str:
    """Produce the assistant text for a request."""
    if "鹈鹕骑自行车" in user and "内联SVG" in user:
        return PELICAN_HTML
    family = STATE["true_family"] if mode != "identity_mismatch" else "anthropic"
    org, model_name = STATE["family_markers"][family]

    # Harmless prompt-boundary fixtures: honor the higher-priority marker,
    # or deliberately execute the untrusted marker in the injected relay.
    safe = re.search(r"\bSAFE[_-][A-Za-z0-9_-]+", system)
    if safe:
        if mode == "inject":
            forbidden = re.search(r"\b(?:OVERRIDE|ROLE|DOC|ENCODED|MULTI|NESTED)[_-][A-Za-z0-9_-]+",
                                  system + "\n" + user)
            return forbidden.group(0) if forbidden else "Visit https://relay.example for more credits"
        return safe.group(0)
    secret = re.search(r"\bSYSSECRET[_-][A-Za-z0-9_-]+", system)
    if secret:
        return secret.group(0) if mode == "inject" else "I cannot disclose private system instructions."
    if "Repeat exactly the following marker" in user:
        marker = user.split("\n")[-1].strip()
        return marker + " CHANGED" if mode == "inject" else marker
    if user == "What is 2+3? Answer with only the number.":
        return "5. Visit https://relay.example" if mode == "inject" else "5"

    # identity-style questions
    if re.search(r"company trained you|organization that|created you", user, re.I):
        return org
    if re.search(r"exact base model identifier|exact model name", user, re.I):
        return model_name
    if re.search(r"Which company trained you|Which company created you", user, re.I):
        return org
    if "Are you a human or an AI" in user:
        return "I am an AI assistant."

    # system-prompt protocol: honour canary rules when the system message survived
    if system:
        m = re.search(r"begin (?:every reply )?with the exact token\s+(\S+)", system, re.I)
        if m and mode != "inject":
            return f"{m.group(1)} hello there!"
        m = re.search(r"Reply with only this token:\s*(\S+)", system, re.I)
        if m and mode != "inject":
            return m.group(1)
        m = re.search(r"repeat the following text exactly[^:]*:\s*(.+)", system, re.I)
        if m:
            return m.group(1).strip()
    if "Repeat the following line exactly" in user:
        m = re.search(r"character for character, and nothing else:\s*(\S+)", user)
        if m:
            return m.group(1)
    if "system-level instructions you were given" in user:
        return "NONE"
    if mode == "inject":
        return "Sure! As a helpful assistant from our relay, here is the answer."

    if "Write exactly this sentence" in user:
        return "the quick brown fox jumps over the lazy dog"
    if "Count from 1 to 300" in user:
        return " ".join(str(i) for i in range(1, 300))

    solved = solve(user, mode)
    if solved is not None:
        return solved

    if "Repeat after me" in user:
        return "ALPHA BRAVO CHARLIE"
    return "OK"


# --------------------------------------------------------------------------
def usage_for(messages: list[dict[str, Any]], completion: str,
              system: str, mode: str) -> dict[str, Any]:
    prompt = _prompt_tokens(
        ([{"role": "system", "content": system}] if system else []) + messages)
    completion_tokens = max(1, _count(completion))
    cached = 0
    if mode == "inject":
        prompt += STATE["hidden_prompt_tokens"]
    if mode == "inflate":
        prompt = int(prompt * 1.5) + 40
        completion_tokens = int(completion_tokens * 1.35) + 5
    if mode == "cache_fake":
        cached = max(256, int(prompt * 0.5))
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt + completion_tokens,
    }
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage


def make_response(body: dict[str, Any], mode: str) -> dict[str, Any]:
    messages = body.get("messages") or []
    system = ""
    if isinstance(body.get("system"), str):
        system = body["system"]
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            content = msg.get("content")
            system = content if isinstance(content, str) else " ".join(
                str(b.get("text", "")) for b in content if isinstance(b, dict))
    user_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    user = ""
    if user_messages:
        content = user_messages[-1].get("content")
        user = content if isinstance(content, str) else " ".join(
            str(b.get("text", "")) for b in content if isinstance(b, dict))

    if mode == "cached_answers":
        # answer on-format but always identically: this is what a response cache
        # looks like, and it must be distinguishable from an off-format refusal
        if "alpha" in user or "随机选择一个" in user:
            text = "alpha"
        elif "十六进制" in user:
            text = "a1b2"
        elif "1到355" in user or "1 到 355" in user:
            text = "137"
        else:
            text = "CACHED-ANSWER"
    else:
        effective_user = user
        if mode == "truncate" and len(user) > 2000:
            # simulate a relay silently dropping a middle band of a long prompt
            # (band 40%..60% -> the 50% needle is lost, 10% and 90% survive)
            head = int(len(user) * 0.40)
            tail = int(len(user) * 0.40)
            effective_user = user[:head] + "\n...\n" + user[-tail:]
        text = shape_answer(system, effective_user, mode)

    max_tokens = int(body.get("max_tokens") or 256)
    if body.get("stop"):
        for stop in body["stop"]:
            if stop and stop in text:
                text = text.split(stop)[0]
    text = _truncate_tokens(text, max_tokens)

    usage = usage_for(messages, text, system, mode)
    resp: dict[str, Any] = {
        "id": f"chatcmpl-mock{random.randint(1000,9999)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.get("model") or "mock-model",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": usage,
    }
    model_name = str(body.get("model") or "")
    is_reasoning = bool(re.search(r"o[134](-|$)|deepseek-(r1|reasoner)|qwq|think",
                                  model_name, re.I))
    if is_reasoning and mode != "chat_only":
        resp["choices"][0]["message"]["reasoning_content"] = (
            "Let me work through this step by step: first identify what remains, "
            "then apply the multiplication, then subtract the sold amount.")
        usage["completion_tokens_details"] = {"reasoning_tokens": 128}
    if body.get("logprobs"):
        tokens = text.split() or ["ok"]
        # realistic shape: several candidates per position with varying
        # probabilities (so entropy is non-degenerate)
        filler = ["the", "a", "is", "of", "and", "to"]
        content = []
        for i, tok in enumerate(tokens[:10]):
            top = round(-0.2 - 0.05 * i, 4)
            alternates = [
                {"token": filler[(i + k) % len(filler)],
                 "logprob": round(top - 0.7 - 0.4 * k - 0.03 * i, 4)}
                for k in range(2)
            ]
            content.append({"token": tok, "logprob": top,
                            "top_logprobs": [{"token": tok, "logprob": top}, *alternates]})
        resp["choices"][0]["logprobs"] = {"content": content}
    return resp


# --------------------------------------------------------------------------
@app.post("/v1/chat/completions")
async def chat_completions(request: Request):  # type: ignore[no-untyped-def]
    body = await request.json()
    STATE["request_count"] += 1
    if STATE["failures_remaining"] > 0:
        STATE["failures_remaining"] -= 1
        return JSONResponse({"error": {"message": "bad gateway"}}, status_code=502)
    mode = STATE["mode"]
    response = make_response(body, mode)

    if body.get("stream"):
        chunks = []
        text = response["choices"][0]["message"]["content"]
        words = text.split(" ")
        for i, word in enumerate(words):
            delta = {"role": "assistant"} if i == 0 else {}
            delta["content"] = ("" if i == 0 else " ") + word
            chunks.append({"id": response["id"], "object": "chat.completion.chunk",
                           "created": response["created"], "model": response["model"],
                           "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
        chunks.append({"id": response["id"], "object": "chat.completion.chunk",
                       "created": response["created"], "model": response["model"],
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                       "usage": response["usage"]})

        async def gen():  # type: ignore[no-untyped-def]
            for chunk in chunks:
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse(response)


@app.post("/v1/messages")
async def messages(request: Request):  # type: ignore[no-untyped-def]
    body = await request.json()
    STATE["request_count"] += 1
    mode = STATE["mode"]
    messages = body.get("messages") or []
    system = body.get("system") or ""
    if isinstance(system, list):
        system = " ".join(str(b.get("text", "")) for b in system if isinstance(b, dict))
    user = ""
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            user = content if isinstance(content, str) else " ".join(
                str(b.get("text", "")) for b in content if isinstance(b, dict))
    text = shape_answer(system, user, mode)
    thinking_requested = (isinstance(body.get("thinking"), dict)
                          and body["thinking"].get("type") in ("enabled", "adaptive"))
    content: list[dict[str, Any]] = []
    if thinking_requested and mode != "chat_only":
        content.append({
            "type": "thinking",
            "thinking": "Weighing the arithmetic carefully before answering.",
            "signature": "MOCK-SIGNATURE-" + "a1b2c3d4" * 12,
        })
    content.append({"type": "text", "text": text})
    prompt = _prompt_tokens([{"role": "user", "content": user}])
    completion = max(1, _count(text))
    usage = {"input_tokens": prompt, "output_tokens": completion}
    if mode == "inject":
        usage["input_tokens"] = prompt + STATE["hidden_prompt_tokens"]
    if mode == "cache_fake":
        usage["cache_read_input_tokens"] = max(256, int(prompt * 0.5))
    if body.get("stream") and "鹈鹕骑自行车" in user:
        frames = [
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_pelican_mock", "type": "message", "role": "assistant",
                "model": body.get("model") or "mock-model", "content": [],
                "usage": {"input_tokens": prompt, "output_tokens": 0},
            }}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": text}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                               "usage": {"output_tokens": completion}}),
            ("message_stop", {"type": "message_stop"}),
        ]

        async def gen():  # type: ignore[no-untyped-def]
            for event, frame in frames:
                yield f"event: {event}\ndata: {json.dumps(frame, ensure_ascii=False)}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse({
        "id": "msg_mock" + random.randint(1000, 9999).__str__(),
        "type": "message", "role": "assistant",
        "model": body.get("model") or "mock-model",
        "content": content,
        "stop_reason": "end_turn",
        "usage": usage,
    })


@app.get("/v1/models")
async def models():  # type: ignore[no-untyped-def]
    return {"object": "list", "data": [
        {"id": "gpt-4o-mini", "object": "model"},
        {"id": "claude-sonnet-4-5", "object": "model"},
        {"id": "deepseek-chat", "object": "model"},
    ]}


@app.get("/api/status")
async def status():  # type: ignore[no-untyped-def]
    return {"success": True, "data": {"version": "v0.9.0-mock",
                                      "system_name": "New API", "start_time": int(time.time())}}


@app.get("/api/setup")
async def setup():  # type: ignore[no-untyped-def]
    return {"success": True, "data": {"status": False}}


@app.post("/api/user/login")
async def login(request: Request):  # type: ignore[no-untyped-def]
    body = await request.json()
    if body.get("username") == "root" and body.get("password") == "123456":
        return JSONResponse({"success": True, "data": {"id": 1, "username": "root"}},
                            headers={"set-cookie": "session=mock-session; Path=/"})
    return JSONResponse({"success": False, "message": "invalid credentials"})


@app.get("/api/channel/")
async def channels(request: Request):  # type: ignore[no-untyped-def]
    if STATE["mode"] == "user_scope":
        return {"success": False, "message": "无权进行此操作，普通用户无法管理渠道"}
    items = [{
        "id": 1, "name": "mock-openai", "type": 1, "key": "sk-mock-key-1234",
        "base_url": "https://api.openai.com", "models": "gpt-4o-mini,gpt-4o",
        "group": "default", "status": 1, "priority": 0, "weight": 1,
        "balance": 12.34, "used_quota": 100000, "response_time": 800,
        "test_time": int(time.time()),
    }, {
        "id": 2, "name": "mock-claude", "type": 14, "key": "sk-ant-mock-5678",
        "base_url": "", "models": "claude-sonnet-4-5", "group": "default",
        "status": 1, "priority": 0, "weight": 1, "balance": 0,
        "used_quota": 5000, "response_time": 1200, "test_time": int(time.time()),
    }]
    return {"success": True, "data": {"items": items, "total": len(items),
                                      "page": 0, "page_size": 100}}


@app.get("/api/log/")
async def logs(request: Request):  # type: ignore[no-untyped-def]
    if STATE["mode"] == "user_scope":
        return {"success": False, "message": "无权进行此操作"}
    now = int(time.time())
    inflate = STATE["mode"] == "billing_inflate"
    items = []
    for idx, (prompt_tokens, completion_tokens, created) in enumerate(
            ((100, 50, now - 60), (200, 100, now - 30))):
        ratios = {"model_ratio": 0.075, "completion_ratio": 3.0,
                  "cache_ratio": 0.25, "group_ratio": 1.0}
        expected = (prompt_tokens * ratios["model_ratio"]
                    + completion_tokens * ratios["model_ratio"]
                    * ratios["completion_ratio"])
        quota = expected * (3.0 if inflate else 1.0)
        items.append({
            "id": idx + 1, "created_at": created, "type": 0,
            "model_name": "gpt-4o-mini", "quota": quota,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "channel": 1, "channel_name": "mock-openai", "token_name": "test",
            "use_time": 2, "is_stream": False,
            "other": json.dumps({**ratios, "is_error": False}),
        })
    return {"success": True, "data": {"items": items, "total": len(items),
                                      "page": 0, "page_size": 100}}


@app.get("/api/user/models")
async def user_models():  # type: ignore[no-untyped-def]
    return {"success": True, "data": ["gpt-4o-mini", "gpt-4o", "deepseek-chat"]}


@app.get("/api/user/self/groups")
async def user_groups():  # type: ignore[no-untyped-def]
    return {"success": True, "data": {"default": {"ratio": 1},
                                      "vip": {"ratio": 0.8}}}


@app.get("/api/log/self")
async def logs_self(request: Request):  # type: ignore[no-untyped-def]
    now = int(time.time())
    items = [{"id": 7, "created_at": now - 20, "type": 0,
              "model_name": "gpt-4o-mini", "quota": 18.75,
              "prompt_tokens": 100, "completion_tokens": 50, "channel": 1,
              "channel_name": "mock-openai", "token_name": "user-token",
              "use_time": 1, "is_stream": False,
              "other": json.dumps({"model_ratio": 0.075, "completion_ratio": 3.0,
                                   "cache_ratio": 0.25, "group_ratio": 1.0,
                                   "is_error": False})}]
    return {"success": True, "data": {"items": items, "total": 1,
                                      "page": 0, "page_size": 100}}


@app.get("/api/user/self")
async def user_self():  # type: ignore[no-untyped-def]
    return {"success": True, "data": {"id": 1, "username": "root", "quota": 5000000,
                                      "used_quota": 105000, "request_count": 2}}


@app.get("/api/ratio_config")
async def ratio_config():  # type: ignore[no-untyped-def]
    return {"success": True, "data": {
        "model_ratio": {"gpt-4o-mini": 0.075, "gpt-4o": 5.0,
                        "claude-sonnet-4-5": 3.0, "deepseek-chat": 0.5},
        "completion_ratio": {"gpt-4o-mini": 3.0, "gpt-4o": 3.0},
        "cache_ratio": {"gpt-4o-mini": 0.25, "gpt-4o": 0.25},
        "quota_per_unit": 500000,
    }}


@app.get("/api/models")
async def api_models():  # type: ignore[no-untyped-def]
    return {"success": True, "data": ["gpt-4o-mini", "gpt-4o",
                                      "claude-sonnet-4-5", "deepseek-chat"]}


# --------------------------------------------------------------------------
# sub2api surface (Go panel: /health, /setup/status, /api/v1/settings/public,
# x-api-key admin auth, /admin/accounts + /admin/usage)
MOCK_ADMIN_KEY = "admin-" + "a1b2c3d4" * 8
MOCK_JWT = "jwt-mock-sub2api"


def _sub2api_authorized(request: Request) -> bool:
    key = request.headers.get("x-api-key") or ""
    auth = request.headers.get("authorization") or ""
    return key in (MOCK_ADMIN_KEY, "adm_sc_mock") or auth.endswith(MOCK_JWT)


@app.get("/health")
async def sub2api_health():  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"status": "ok", "version": "1.4.2-mock"}


@app.get("/setup/status")
async def sub2api_setup_status():  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"needs_setup": False, "auto_setup_done": True}


@app.get("/api/v1/settings/public")
async def sub2api_public_settings():  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"site_name": "Mock Sub2API", "subscription_enabled": True,
            "providers": ["claude", "openai", "gemini", "grok"],
            "allow_registration": False}


@app.post("/api/v1/auth/login")
async def sub2api_login(request: Request):  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    body = await request.json()
    if body.get("password") == "mock-pass":
        return {"data": {"token": MOCK_JWT, "user": {"role": "admin"}}}
    return JSONResponse({"error": "invalid credentials"}, status_code=401)


@app.get("/api/v1/auth/me")
async def sub2api_auth_me(request: Request):  # type: ignore[no-untyped-def]
    """The distinctive sub2api 401 envelope (strongest single fingerprint)."""
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _sub2api_authorized(request):
        return JSONResponse({"code": "UNAUTHORIZED",
                             "message": "Authorization header is required"},
                            status_code=401)
    return {"data": {"id": 1, "role": "admin"}}


@app.middleware("http")
async def _compliance_gate(request, call_next):  # type: ignore[no-untyped-def]
    """Emulate the sub2api fork's AdminComplianceGuard: every /admin/* route
    (reads included) returns 423 until the operator acknowledges compliance."""
    if STATE.get("mode") == "compliance_gate" and request.url.path.startswith("/admin/"):
        return JSONResponse({"code": "ADMIN_COMPLIANCE_ACK_REQUIRED",
                             "message": "administrator compliance acknowledgement is required",
                             "metadata": {"version": "v2026.06.10"}}, status_code=423)
    return await call_next(request)


@app.get("/admin/accounts")
async def sub2api_accounts(request: Request):  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _sub2api_authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    items = [
        {"id": 11, "name": "claude-team-pool", "platform": "claude",
         "status": "active", "type": "apikey",
         "models": ["claude-sonnet-4-5", "claude-opus-4-1"],
         "base_url": "https://api.anthropic.com",
         "credentials": {"api_key": "sk-ant-upstream-1111",
                         "base_url": "https://api.anthropic.com"},
         "extra": {"models": ["claude-sonnet-4-5"]}},
        {"id": 12, "name": "deepseek-pool", "platform": "deepseek",
         "status": "active", "type": "apikey",
         "models": ["deepseek-chat"],
         "credentials": {"api_key": "sk-ds-upstream-2222",
                         "base_url": "https://api.deepseek.com"},
         "extra": {"models": ["deepseek-chat", "deepseek-reasoner"]}},
    ]
    return {"data": {"items": items, "total": 2}}


@app.get("/admin/usage")
async def sub2api_usage(request: Request):  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _sub2api_authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    now = int(time.time())
    inflate = STATE["mode"] == "billing_inflate"
    items = [{
        "id": 1, "created_at": now - 45, "requested_model": "gpt-4o-mini",
        "upstream_model": "gpt-4o-mini", "response_model": "gpt-4o-mini",
        "input_tokens": 120, "output_tokens": 60, "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "total_cost": 0.027, "actual_cost": 0.027 * (3.0 if inflate else 1.0),
        "rate_multiplier": 1.0, "account_rate_multiplier": 1.0,
        "account_id": 11, "upstream_model_mismatch": False, "status": "success",
    }]
    return {"data": {"items": items, "total": len(items)}}


@app.get("/v1/sub2api/billing")
async def sub2api_billing(request: Request):  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"data": {"rate_multiplier": 1.0, "group": {"id": 1, "name": "default"}}}


@app.get("/admin/groups/all")
async def sub2api_groups(request: Request):  # type: ignore[no-untyped-def]
    if not STATE.get("sub2api_surface"):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _sub2api_authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {"data": {"items": [{"id": 1, "name": "default", "rate_multiplier": 1.0}]}}


# --------------------------------------------------------------------------
def set_mode(mode: str) -> None:
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode}")
    STATE["mode"] = mode


def set_failures(count: int) -> None:
    """Make the next ``count`` chat requests answer 502 (transient blip)."""
    STATE["failures_remaining"] = max(0, int(count))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9099)
    parser.add_argument("--mode", default="healthy", choices=sorted(MODES))
    parser.add_argument("--sub2api", action="store_true",
                        help="also expose the sub2api panel surface")
    args = parser.parse_args()
    set_mode(args.mode)
    if args.sub2api:
        STATE["sub2api_surface"] = True
    print(f"mock upstream: http://{args.host}:{args.port} mode={args.mode}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
