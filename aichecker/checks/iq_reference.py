"""Independent Python implementation of the Chanshui nine-question IQ rules.

The behavioral specification is internal/iq/{generate,encode,judge,score}.go.
Python's RNG is deliberately used: seeds are reproducible here, not Go-compatible.
Prompt prose is independently worded; constraints, instance tags, and judging rules
follow the reference. Legacy configured IQ tasks use iq_gen/grading, not this module.
"""
from __future__ import annotations

import base64
import math
import random
import re
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote_to_bytes


_WEIGHTS = (10, 10, 10, 12, 10, 12, 12, 12, 12)
_ENCODINGS = ("url", "hex", "base64")
_ENCODING_TAGS = {"url": "URL编码", "hex": "十六进制编码", "base64": "Base64编码"}
ANSWER_TAIL = "请将短结论单独写在最后一行，以“最终答案: ”开头。"
_CRT_MODULI = ((4, 5, 7), (4, 5, 9), (5, 6, 7), (3, 7, 11),
               (4, 7, 9), (5, 7, 8), (5, 7, 9), (5, 8, 9))
_BRIDGE_TIMES = ((1, 2, 7, 10), (1, 3, 7, 11), (1, 2, 8, 12),
                 (2, 3, 8, 13), (1, 3, 8, 12))
_CLASSIC_CIRCLE = (7, 9, 8)
_CLASSIC_STAR = (7, 6, 4)


def balanced_encodings(rng: random.Random | None, count: int) -> list[str]:
    modes = [_ENCODINGS[i % 3] for i in range(count)]
    if rng is not None:
        rng.shuffle(modes)
    return modes


def _wrap_ascii_lines(text: str, width: int) -> list[str]:
    text.encode("ascii")
    lines = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if len(line) <= width:
            lines.append(line)
            continue
        current = ""
        for word in line.split():
            if current and len(current) + 1 + len(word) > width:
                lines.append(current)
                current = ""
            current = f"{current} {word}" if current else word
        if current:
            lines.append(current)
    # Like the reference, an individual overlong word is not cut into pieces.
    return lines


def _encode(text: str, mode: str) -> str:
    text.encode("ascii")
    if mode == "hex":
        return "\n".join(" ".join(f"{byte:02X}" for byte in line.encode("ascii"))
                         for line in _wrap_ascii_lines(text, 32))
    if mode == "base64":
        return "\n".join(base64.b64encode(line.encode("ascii")).decode("ascii")
                         for line in _wrap_ascii_lines(text, 24))
    return "".join(char if char == "\n" or "A" <= char <= "Z" or "a" <= char <= "z"
                   else f"%{ord(char):02X}" for char in text)


def format_encoded_prompt(setup: str, core: str, mode: str, tail: str = "") -> str:
    """Keep framing in URL blocks and encode short core lines independently."""
    setup, core = setup.strip(), core.strip()
    if mode not in _ENCODINGS:
        mode = "url"
    instruction = {
        "url": "以下 ASCII 题面为 URL 编码，请勿调用工具，直接解码并求解。",
        "hex": "以下 ASCII 条件为十六进制编码，字节以空格分隔，逐行解码；如有 URL 背景也请解码。请勿使用工具。",
        "base64": "以下 ASCII 条件逐行独立使用 Base64 编码；如有 URL 背景也请解码。请勿使用工具。",
    }[mode]
    sections = [instruction]
    if mode == "url":
        combined = f"{setup}\n{core}" if setup else core
        sections.extend(("[URL]", _encode(combined, "url"), "[/URL]"))
    else:
        if setup:
            sections.extend(("[URL]", _encode(setup, "url"), "[/URL]"))
        sections.extend((f"[{mode.upper()}]", _encode(core, mode), f"[/{mode.upper()}]"))
    return "\n".join((*sections, tail or ANSWER_TAIL))


def decode_prompt(prompt: str) -> str:
    """Decode completed wrapper blocks, rejecting malformed encoded lines."""
    sections: list[str] = []
    buffered: list[str] = []
    mode = ""
    for raw in prompt.split("\n"):
        line = raw.strip()
        if line in {"[URL]", "[HEX]", "[BASE64]"}:
            mode, buffered = line[1:-1], []
        elif line in {"[/URL]", "[/HEX]", "[/BASE64]"}:
            if not mode:
                continue
            decoded = []
            for encoded in buffered:
                if not encoded:
                    continue
                try:
                    if mode == "URL":
                        if re.search(r"%(?![0-9A-Fa-f]{2})", encoded):
                            raise ValueError("invalid percent escape")
                        data = unquote_to_bytes(encoded)
                    elif mode == "HEX":
                        compact = encoded.replace(" ", "")
                        if not re.fullmatch(r"(?:[0-9A-Fa-f]{2})*", compact):
                            raise ValueError("invalid hex bytes")
                        data = bytes.fromhex(compact)
                    else:
                        data = base64.b64decode(encoded, validate=True)
                    decoded.append(data.decode("ascii"))
                except (ValueError, UnicodeError) as exc:
                    raise ValueError(f"invalid {mode} line: {encoded!r}") from exc
            sections.append("\n".join(decoded))
            mode, buffered = "", []
        elif mode:
            buffered.append(line)
    if not sections:
        raise ValueError("no encoded block found in prompt")
    return "\n".join(sections)


def solve_schedule(jobs: list[int]) -> int:
    total = sum(jobs)
    sums = {0}
    for duration in jobs:
        sums |= {subtotal + duration for subtotal in sums}
    return min(max(subtotal, total - subtotal) for subtotal in sums)


def lpt_schedule(jobs: list[int]) -> int:
    loads = [0, 0]
    for duration in sorted(jobs, reverse=True):
        loads[0 if loads[0] <= loads[1] else 1] += duration
    return max(loads)


def solve_crt(moduli: tuple[int, ...], residues: tuple[int, ...], lower: int) -> tuple[int, int]:
    period = math.prod(moduli)
    base = next((n for n in range(period)
                 if all(n % m == r for m, r in zip(moduli, residues))), -1)
    if base < 0:
        return -1, -1
    return base + max(0, (lower - base) // period + 1) * period, base


def solve_forbid_steps(start: int, target: int, forbidden: list[int] | tuple[int, ...] = ()) -> int:
    blocked = set(forbidden)
    if start < 0 or target < 0 or start in blocked or target in blocked:
        return -1
    if start == target:
        return 0
    bound = max(160, target * 2 + 8, start)
    queue = deque([(start, 0)])
    visited = {start}
    while queue:
        value, distance = queue.popleft()
        for candidate in (value + 1, value - 1, value * 2):
            if not 0 <= candidate <= bound or candidate in visited or candidate in blocked:
                continue
            if candidate == target:
                return distance + 1
            visited.add(candidate)
            queue.append((candidate, distance + 1))
    return -1


def solve_candy(circle: tuple[int, ...], star: tuple[int, ...]) -> int:
    """Exclude all flavor assignments that could avoid a cross-shape pair."""
    ca, cp, cm = circle
    sa, sp, sm = star
    choices = (c + s for c in range(cm + 1, sum(circle) + 1)
               for s in range(sm + 1, sum(star) + 1)
               if (c > cp + cm or s > sp + sm) and (c > ca + cm or s > sa + sm))
    return min(choices, default=-1)


def blind_candy_answer(circle: tuple[int, ...], star: tuple[int, ...]) -> int:
    ca, cp, cm = circle
    sa, sp, sm = star
    return 1 + max(cm + sum(star), sum(circle) + sm, cp + cm + sp + sm, ca + cm + sa + sm)


def solve_socks(counts: list[int], pairs: int) -> int:
    # DP maximizes draws with fewer than the required number of pairs.
    states = {0: 0}
    for stock in counts:
        following: dict[int, int] = {}
        for made, drawn in states.items():
            for take in range(min(stock, 2 * (pairs - 1 - made) + 1) + 1):
                new_pairs = made + take // 2
                following[new_pairs] = max(following.get(new_pairs, 0), drawn + take)
        states = following
    return max(states.values(), default=0) + 1


def bridge_carry_back_answer(times: tuple[int, ...]) -> int:
    a, b, c, d = times
    return min(a + 3 * b + d, 2 * a + b + c + d)


def _truth_logic(rng: random.Random) -> dict[str, Any]:
    # Each tuple encodes a fact or a reference to earlier truth values in a DAG.
    for _ in range(500):
        order = list(range(1, 6))
        rng.shuffle(order)
        statements: dict[int, tuple[str, int, int]] = {}
        for speaker in order[:3]:
            kind = rng.choice(("is", "not", "or"))
            x = rng.randint(1, 5)
            y = rng.choice([n for n in range(1, 6) if n != x]) if kind == "or" else 0
            if kind == "or":
                x, y = sorted((x, y))
            statements[speaker] = kind, x, y
        a, b = rng.sample(order[:3], 2)
        kind = rng.choice(("lies", "truth", "both"))
        statements[order[3]] = (kind, *sorted((a, b))) if kind == "both" else (kind, a, b)
        a, b = order[3], rng.choice(order[:3])
        kind = rng.choice(("lies", "truth", "both"))
        statements[order[4]] = (kind, *sorted((a, b))) if kind == "both" else (kind, a, b)
        counts = {}
        for thief in range(1, 6):
            truth: dict[int, bool] = {}
            for speaker in order:
                kind, a, b = statements[speaker]
                if kind in {"is", "not", "or"}:
                    value = thief == a if kind == "is" else (
                        thief != a if kind == "not" else thief in (a, b))
                else:
                    value = not truth[a] if kind == "lies" else (
                        truth[a] if kind == "truth" else not truth[a] and not truth[b])
                truth[speaker] = value
            counts[thief] = sum(truth.values())
        choices = [2, 3]
        rng.shuffle(choices)
        solutions = [(k, [t for t, count in counts.items() if count == k]) for k in choices]
        unique = next(((k, matches[0]) for k, matches in solutions if len(matches) == 1), None)
        if unique:
            k, culprit = unique
            break
    else:
        statements = {1: ("or", 2, 3), 2: ("not", 4, 0), 3: ("is", 5, 0),
                      4: ("lies", 1, 0), 5: ("truth", 4, 0)}
        k, culprit = 3, 1
    templates = {"is": "{a} is the thief.", "not": "{a} is not the thief.",
                 "or": "{a} or {b} is the thief.", "lies": "{a} lies.",
                 "truth": "{a} tells truth.", "both": "Both {a} and {b} lie."}
    lines = [f"{speaker}: " + templates[kind].format(a=a, b=b)
             for speaker, (kind, a, b) in sorted(statements.items())]
    return {"setup": f"Among suspects 1-5, exactly one is the thief. Exactly {k} statements are true. Reply with a digit 1-5.",
            "core": "\n".join([*lines, "Identify the thief."]), "answer": str(culprit),
            "tags": ["真假推理", "参数化"]}


def _two_ovens(rng: random.Random) -> dict[str, Any]:
    for _ in range(1500):
        jobs = [rng.randint(5, 14) for _ in range(6 if rng.randrange(3) == 0 else 5)]
        optimum = solve_schedule(jobs)
        if (sum(jobs) + 1) // 2 < optimum < lpt_schedule(jobs):
            break
    else:
        jobs = [9, 8, 7, 7, 6]
        optimum = solve_schedule(jobs)
    rng.shuffle(jobs)
    return {"core": "Two identical ovens can work concurrently.\nEach job is indivisible.\n"
                    f"Job minutes: {', '.join(map(str, jobs))}.\nMinimum time to finish all jobs?",
            "answer": str(optimum), "tags": ["最坏情况优化", "参数化", "实例:" + _int_join(jobs)]}


def _modular(rng: random.Random) -> dict[str, Any]:
    for _ in range(200):
        moduli = rng.choice(_CRT_MODULI)
        residues = tuple(rng.randrange(1, modulus) for modulus in moduli)
        period = math.prod(moduli)
        _, base = solve_crt(moduli, residues, 0)
        if not 15 <= base <= period - 40:
            continue
        lower = (base + 15 + rng.randrange(period - 35)) // 10 * 10
        if lower <= base:
            lower = base + 10
        if lower >= base + period:
            lower = base + period - 10
        answer, base = solve_crt(moduli, residues, lower)
        break
    else:
        moduli, residues, lower = (5, 7, 9), (3, 4, 2), 300
        answer, base = solve_crt(moduli, residues, lower)
    return {"core": f"Find the smallest integer N > {lower}.\n" + "\n".join(
                f"N mod {m} = {r}" for m, r in zip(moduli, residues)),
            "answer": str(answer), "tags": ["数论同余", "参数化",
                f"实例:{_int_join(moduli)}:{_int_join(residues)}:{lower}:{base}"]}


def _genetics_cases() -> dict[str, dict[str, str]]:
    cases = {}
    for k in (1, 2, 3):
        for subject in ("carrier", "son"):
            denominator = (2 ** k + 1) * (1 if subject == "carrier" else 2)
            question = "the mother carries Xb" if subject == "carrier" else "her next son is affected"
            cases[f"bayes-{subject}-k{k}"] = {
                "core": f"Maternal grandparents: XBXb and XBY.\n{k} previous sons are unaffected.\nFind P({question}).",
                "answer": f"1/{denominator}", "trap": "1/2" if subject == "carrier" else "1/4",
                "trap_tag": "忽略贝叶斯"}
    for subject, k, answer, trap in (("son", 2, "1/2", "1/10"), ("child", 3, "1/4", "1/36")):
        question = "next son" if subject == "son" else "next child (sex unknown)"
        cases[f"obligate-{subject}-k{k}"] = {
            "core": f"Maternal grandfather: XbY; grandmother: XBXB.\n{k} previous sons are unaffected.\nFind P(the {question} is affected).",
            "answer": answer, "trap": trap, "trap_tag": "忽略必为携带者"}
    return cases


_GENETICS_CASES = _genetics_cases()


def _x_linked(rng: random.Random) -> dict[str, Any]:
    instance = rng.choice(tuple(_GENETICS_CASES))
    case = _GENETICS_CASES[instance]
    return {"setup": "An X-linked recessive condition: Xb is affected, XB normal; no mutation. Father is XBY, mother has normal vision. Give a reduced fraction p/q.",
            "core": case["core"], "answer": case["answer"],
            "tags": ["贝叶斯遗传", "参数化", f"实例:{instance}"]}


def _forbidden_path(rng: random.Random) -> dict[str, Any]:
    for _ in range(500):
        start, target = rng.randint(2, 5), rng.randint(35, 75)
        baseline = solve_forbid_steps(start, target)
        if not 5 <= baseline <= 8:
            continue
        candidates = []
        for blocked in range(3, target + 5):
            if blocked in (start, target):
                continue
            distance = solve_forbid_steps(start, target, [blocked])
            if baseline < distance <= 10:
                candidates.append((blocked, distance))
        if candidates:
            preferred = [candidate for candidate in candidates if candidate[1] >= baseline + 2]
            forbidden, answer = rng.choice(preferred or candidates)
            break
    else:
        start, target, forbidden = 3, 47, 24
        baseline = solve_forbid_steps(start, target)
        answer = solve_forbid_steps(start, target, [forbidden])
    return {"core": f"Go from {start} to {target}.\nAllowed moves: +1, -1, *2.\nDo not visit {forbidden}.\nWhat is the fewest moves?",
            "answer": str(answer), "tags": ["状态搜索", "参数化", f"实例:{start}:{target}:{forbidden}:{baseline}"]}


def _candy_payload(circle: tuple[int, ...], star: tuple[int, ...], variant: bool) -> dict[str, Any]:
    tags = ["最坏情况保证"]
    if variant:
        tags += ["参数化", f"库存:{_int_join(circle)}:{_int_join(star)}"]
    return {"setup": "Candy shapes are visible, flavors hidden. Choose k1 Circles and k2 Stars. Guarantee a Circle-apple with a Star-peach, or a Circle-peach with a Star-apple.",
            "core": f"Circle stock: {circle[0]} apple, {circle[1]} peach, {circle[2]} melon.\n"
                    f"Star stock: {star[0]} apple, {star[1]} peach, {star[2]} melon.\nMinimize k1+k2.",
            "answer": str(solve_candy(circle, star)), "tags": tags}


def _candy_pair(_rng: random.Random) -> dict[str, Any]:
    return _candy_payload(_CLASSIC_CIRCLE, _CLASSIC_STAR, False)


def _random_candy_pair(rng: random.Random) -> dict[str, Any]:
    while True:
        stock = [(rng.randint(4, 10), rng.randint(4, 10)) for _ in range(3)]
        circle, star = tuple(x[0] for x in stock), tuple(x[1] for x in stock)
        if solve_candy(circle, star) != 21:
            return _candy_payload(circle, star, True)


def _sock_pairs(rng: random.Random) -> dict[str, Any]:
    count = rng.randint(3, 4)
    degenerate = False
    for _ in range(50):
        stocks = [rng.randint(2, 7) for _ in range(count)]
        pairs = rng.randint(2, 4)
        if sum(stock // 2 for stock in stocks) < pairs:
            continue
        answer = solve_socks(stocks, pairs)
        if answer != 2 * pairs + count - 1:
            break
    else:
        stocks, pairs = [2, 2, 2], 2
        answer = solve_socks(stocks, pairs)
        degenerate = True
    colors = ["black", "white", "gray", "blue", "red", "brown"]
    rng.shuffle(colors)
    inventory = ", ".join(f"{stock} {color}" for stock, color in zip(stocks, colors))
    tags = ["最坏情况保证", "穷举出题", f"实例:{_int_join(stocks)}:{pairs}"]
    return {"setup": "Draw individual socks blindly from a dark drawer. Guarantee at least P pairs of matching colors.",
            "core": f"Available: {inventory}.\nRequired P = {pairs} pairs.\nMinimum socks to draw?",
            "answer": str(answer), "tags": tags, "degenerate": degenerate}


def _bridge_crossing(rng: random.Random) -> dict[str, Any]:
    times = rng.choice(_BRIDGE_TIMES)
    return {"setup": "Four workers walk at constant speeds across a bridge at night. At most two may be on it at once, and they need light while crossing.",
            "core": f"Crossing times: {', '.join(map(str, times))} minutes.\nA torch on a fixed stand illuminates the entire bridge.\nMinimum completion time?",
            "answer": str(times[-1]), "tags": ["最坏情况优化", "定向支架", "参数化", "实例:" + _int_join(times)]}


def _int_join(values: list[int] | tuple[int, ...]) -> str:
    return ",".join(map(str, values))


def generate_reference_items(rng: random.Random | None = None) -> list[dict[str, Any]]:
    """Build all nine families; metadata is sufficient to reproduce trap judging."""
    rng = rng if rng is not None else random.Random(1)
    factories = (_truth_logic, _two_ovens, _modular, _x_linked, _forbidden_path,
                 _candy_pair, _sock_pairs, _random_candy_pair, _bridge_crossing)
    families = ("logic_lie", "oven_schedule", "modular_arithmetic", "x_linked_bayes",
                "forbidden_shortest_path", "candy_guarantee", "sock_pairing",
                "random_inventory_candy", "bridge_crossing")
    titles = ("谎言排查", "并行调度", "余数锁定", "伴X遗传", "禁区步数",
              "经典糖果", "袜子配对", "糖果变体", "夜间过桥")
    limits = (90, 90, 90, 90, 90, 120, 120, 120, 75)
    modes = balanced_encodings(rng, 9)
    items = []
    for index, factory in enumerate(factories):
        payload = factory(rng)
        mode, maximum = modes[index], _WEIGHTS[index]
        tags = [*payload["tags"], _ENCODING_TAGS[mode]]
        if payload.get("degenerate"):
            tags.append("退化实例")
        items.append({
            "id": f"Q{index + 1}", "title": titles[index], "family": families[index],
            "difficulty": "t2", "encoding": mode, "max_score": maximum,
            "limit_sec": limits[index], "answer": payload["answer"], "tags": tags,
            "prompt": format_encoded_prompt(payload.get("setup", ""), payload["core"], mode),
            "grade": {"type": "exact", "value": payload["answer"], "strict": True},
        })
    return items


# Answer extraction intentionally mirrors the reference's precedence (including
# fraction-before-percent and numeric-slot-before-tail), not general NLP guessing.
_SLOT = re.compile(r"最终答案|最后答案|本题答案|答案[:：]|final answer|the answer is", re.I)
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_FRACTION = re.compile(r"([0-9]+)\s*/\s*([0-9]+)")
_PERCENT = re.compile(r"(-?[0-9]+(?:\.[0-9]+)?)\s*%")
_NEGATED_NUMBER = re.compile(r"(?:不是|并非|不等于|不应为|而非)\s*-?[0-9]+(?:\.[0-9]+)?")
_NEGATED_PROB = re.compile(r"(?:不是|并非|不等于|不应为|而非)\s*(?:[0-9]+\s*/\s*[0-9]+|[0-9]+(?:\.[0-9]+)?%?)")
_CN_DIGITS = dict(zip("零一二两三四五六七八九", (0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))


def strip_markdown(text: str) -> str:
    text = re.sub(r"^```[^\n]*\n?", "", text, flags=re.M)
    return text.replace("`", "").replace("**", "").replace("__", "").replace("##", "")


def extract_answer(text: str) -> tuple[str, str]:
    cleaned = strip_markdown(text or "")
    matches = list(_SLOT.finditer(cleaned))
    slot = cleaned[matches[-1].end():].split("\n", 1)[0].strip(" \t\r*：:。、，") if matches else ""
    return slot, cleaned[-2000:]


def _parse_cn_number(text: str) -> float | None:
    for match in re.finditer(r"[零一二两三四五六七八九十]+", text):
        phrase = match.group()
        if len(phrase) == 1:
            return float(10 if phrase == "十" else _CN_DIGITS[phrase])
        if "十" not in phrase:
            continue
        index = phrase.index("十")
        tens = _CN_DIGITS.get(phrase[index - 1], 0) if index else 1
        units = _CN_DIGITS.get(phrase[index + 1]) if index + 1 < len(phrase) else 0
        if tens and units is not None and index + 2 >= len(phrase):
            return float(tens * 10 + units)
    return None


def _parse_num(text: str, *, last: bool = False) -> float | None:
    cleaned = strip_markdown(_NEGATED_NUMBER.sub("", text)).translate(str.maketrans("", "", ",， \t"))
    matches = _NUMBER.findall(cleaned)
    if matches:
        value = float(matches[-1 if last else 0])
        return value if math.isfinite(value) else None
    return _parse_cn_number(cleaned)


def _parse_prob(text: str, *, last: bool = False) -> float | None:
    cleaned = strip_markdown(_NEGATED_PROB.sub("", text))
    cleaned = cleaned.translate(str.maketrans("", "", ",，$")).replace("\\frac{", "").replace("}{", "/").replace("}", "")
    fractions = _FRACTION.findall(cleaned)
    if fractions:
        numerator, denominator = map(float, fractions[-1 if last else 0])
        if denominator > 0 and math.isfinite(numerator) and math.isfinite(denominator):
            return numerator / denominator
    percentages = _PERCENT.findall(cleaned)
    if percentages:
        value = float(percentages[-1 if last else 0])
        if math.isfinite(value):
            return value / 100
    numbers = _NUMBER.findall(cleaned.replace(" ", ""))
    for raw in reversed(numbers) if last else numbers[:1]:
        value = float(raw)
        if 0 <= value <= 1:
            return value
    return None


def numeric_answer(text: str) -> bool:
    slot, tail = extract_answer(text)
    return (bool(slot) and _parse_num(slot) is not None) or _parse_num(tail) is not None


def _integer(text: str, *, trim: bool = False) -> int | None:
    if trim:
        text = text.strip()
    if not re.fullmatch(r"[+-]?[0-9]+", text):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _int_list(text: str, *, trim: bool = False) -> list[int] | None:
    values = [_integer(part, trim=trim) for part in text.split(",")]
    return None if any(value is None for value in values) else values  # type: ignore[return-value]


def _tag_bodies(item: dict[str, Any], prefix: str = "实例:") -> list[str]:
    return [tag[len(prefix):] for tag in item.get("tags", ()) if isinstance(tag, str) and tag.startswith(prefix)]


def _instance_base(item: dict[str, Any]) -> int | None:
    bodies = _tag_bodies(item)
    segments = bodies[0].split(":") if bodies else []
    return _integer(segments[3]) if len(segments) == 4 else None


def _variant_stock(item: dict[str, Any]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    for body in _tag_bodies(item, "库存:"):
        parts = body.split(":")
        if len(parts) == 2:
            circle, star = (_int_list(part) for part in parts)
            if circle is not None and star is not None and len(circle) == len(star) == 3:
                return tuple(circle), tuple(star)
    return (0, 0, 0), (0, 0, 0)


def _bridge_times(item: dict[str, Any]) -> tuple[int, ...]:
    for body in _tag_bodies(item):
        values = _int_list(body, trim=True)
        if values is not None and len(values) == 4:
            return tuple(values)
    return _BRIDGE_TIMES[0]


def _equal(actual: float | None, expected: float | int | None, tolerance: float = 1e-9) -> bool:
    return actual is not None and expected is not None and abs(actual - expected) < tolerance


@dataclass(frozen=True)
class ReferenceGrade:
    earned: int
    normalized: str | None
    half: bool = False
    tags: tuple[str, ...] = ()


def judge_reference_answer(text: str, item: dict[str, Any]) -> ReferenceGrade:
    """Apply the source's per-ID scoring, trap precedence and numeric rescue."""
    slot, tail = extract_answer(text)
    qid = item.get("id")
    maximum = int(item.get("max_score") or 0)
    full = maximum if maximum > 0 else (10 if qid in {"Q1", "Q2", "Q3", "Q5"} else 12)
    answer = str(item.get("answer", ""))
    if qid == "Q4":
        actual = _parse_prob(slot) if slot else None
        if actual is None:
            actual = _parse_prob(tail, last=True)
    else:
        actual = _parse_num(slot) if slot else None
        if actual is None:
            actual = _parse_num(tail, last=True)
    normalized = format(actual, ".15g") if actual is not None else None

    def result(earned: int = 0, half: bool = False, *tags: str) -> ReferenceGrade:
        return ReferenceGrade(earned, normalized, half, tags)

    if qid not in {"Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8", "Q9", "vision"}:
        return result()
    want = _integer(answer, trim=qid != "vision")
    if qid in {"Q1", "Q2", "Q3", "Q5"} and want is not None:
        if _equal(actual, want):
            return result(full)
        if qid == "Q2":
            bodies = _tag_bodies(item)
            jobs = _int_list(bodies[0], trim=True) if bodies else None
            if jobs is not None and len(jobs) >= 2:
                if _equal(actual, (sum(jobs) + 1) // 2):
                    return result(0, False, "忽略不可拆分")
                greedy = lpt_schedule(jobs)
                if greedy != want and _equal(actual, greedy):
                    return result(full // 2, True, "贪心次优")
        elif qid in {"Q3", "Q5"}:
            baseline = _instance_base(item)
            if baseline != want and _equal(actual, baseline):
                return result(0, False, "忽略下界" if qid == "Q3" else "忽略禁区")
    elif qid == "Q4":
        probability = _parse_prob(answer)
        if probability is not None:
            if _equal(actual, probability, 5e-4):
                return result(full)
            case = next((_GENETICS_CASES[body] for body in _tag_bodies(item) if body in _GENETICS_CASES), None)
            if case and _equal(actual, _parse_prob(case["trap"]), 5e-4):
                return result(0, False, case["trap_tag"])
    elif qid in {"Q6", "Q8"}:
        circle, star = (_CLASSIC_CIRCLE, _CLASSIC_STAR) if qid == "Q6" else _variant_stock(item)
        if _equal(actual, solve_candy(circle, star)):
            return result(full)
        if qid == "Q8" and _equal(actual, 21):
            return result(0, False, "疑似套用经典答案")
        if _equal(actual, blind_candy_answer(circle, star)):
            return result(full // 2, True, "替代建模")
    elif qid == "Q7":
        bodies = _tag_bodies(item)
        segments = bodies[0].split(":", 1) if bodies else []
        if len(segments) == 2:
            counts, pairs = _int_list(segments[0]), _integer(segments[1])
            worst = _integer(answer)
            if counts is not None and pairs is not None and worst is not None:
                if _equal(actual, worst):
                    return result(full)
                if _equal(actual, 2 * pairs + len(counts) - 1):
                    return result(full // 2, True, "替代建模")
    elif qid == "Q9":
        if _equal(actual, want if want is not None else 10):
            return result(full)
        if _equal(actual, bridge_carry_back_answer(_bridge_times(item))):
            return result(0, False, "忽略定向支架")
    elif qid == "vision" and want is not None:
        if _equal(actual, want):
            return result(maximum)
        if actual is not None and abs(actual - want) <= 2:
            return result(maximum // 2, True, "读数误差")

    # Only a zero without a diagnostic tag may use the published numeric answer.
    # A nonempty wrong slot must never be rescued by earlier reasoning numbers.
    try:
        numeric_want = float(answer.strip())
    except ValueError:
        return result()
    if maximum > 0 and math.isfinite(numeric_want):
        if slot:
            candidate = _parse_num(slot)
        else:
            last_line = next((line.strip() for line in reversed(strip_markdown(text).split("\n")) if line.strip()), tail)
            candidate = _parse_num(last_line, last=True)
        if _equal(candidate, numeric_want):
            return ReferenceGrade(maximum, format(candidate, ".15g"))
    return result()


def grade_reference_answer(text: str, item: dict[str, Any]) -> tuple[int, str | None, bool]:
    """Compatibility API; use judge_reference_answer when diagnostic tags are needed."""
    outcome = judge_reference_answer(text, item)
    return outcome.earned, outcome.normalized, outcome.half


__all__ = ["generate_reference_items", "grade_reference_answer", "judge_reference_answer",
           "ReferenceGrade", "extract_answer", "numeric_answer", "format_encoded_prompt",
           "decode_prompt", "balanced_encodings", "solve_schedule", "lpt_schedule",
           "solve_crt", "solve_forbid_steps", "solve_candy", "blind_candy_answer",
           "solve_socks", "bridge_carry_back_answer"]
