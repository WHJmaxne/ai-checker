"""Deterministic IQ item generator.

Every generated item is *self-contained and machine-gradable*: the answer is
computed locally, so grading never needs an LLM judge (no judge bias, no
extra cost, fully reproducible). Items are generated from the run's seeded
RNG, so repeat runs against the same target produce the same items, while
different runs (or a fresh seed) produce fresh ones — resisting any attempt
by a relay to memorise a static question bank.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import random
from typing import Any

GRADE_TYPES = {"numeric_eq", "exact", "regex_any", "json_valid"}


def _item(item_id: str, family: str, difficulty: str, prompt: str,
          grade_spec: dict[str, Any], max_tokens: int = 200) -> dict[str, Any]:
    strict_grade = dict(grade_spec)
    strict_grade.setdefault("strict", True)
    return {
        "id": item_id, "family": family, "difficulty": difficulty,
        "prompt": prompt, "grade": strict_grade, "max_tokens": max_tokens,
    }


# --------------------------------------------------------------------------
# generators — each returns a list of items for a difficulty tier
# --------------------------------------------------------------------------
def gen_arithmetic(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    steps = {"t1": 3, "t2": 5, "t3": 7}[difficulty]
    bound = {"t1": 20, "t2": 90, "t3": 300}[difficulty]
    items = []
    for i in range(count):
        value = rng.randint(2, bound)
        expr = str(value)
        for _ in range(steps - 1):
            op = rng.choice(["+", "-", "*"] if difficulty != "t1" else ["+", "-"])
            operand = rng.randint(2, bound)
            if op == "-" and operand > value and difficulty == "t1":
                op, operand = "+", operand
            expr = f"({expr} {op} {operand})"
            if op == "+":
                value += operand
            elif op == "-":
                value -= operand
            else:
                value *= operand
        items.append(_item(
            f"iq.arith.{difficulty}.{i}", "arithmetic", difficulty,
            f"Compute exactly: {expr}. Respond with only the final number.",
            {"type": "numeric_eq", "value": value, "tolerance": 0},
            max_tokens=60,
        ))
    return items


def gen_letter_count(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    length = {"t1": 14, "t2": 26, "t3": 42}[difficulty]
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    items = []
    for i in range(count):
        letter = rng.choice(alphabet)
        word = "".join(rng.choice(alphabet) for _ in range(length))
        # ensure a non-trivial count
        word_list = list(word)
        for pos in rng.sample(range(length), min(4, length)):
            word_list[pos] = letter
        word = "".join(word_list)
        expected = word.count(letter)
        items.append(_item(
            f"iq.letter.{difficulty}.{i}", "letter_count", difficulty,
            f"How many times does the letter '{letter}' appear in this string: {word}\n"
            "Respond with only the number.",
            {"type": "numeric_eq", "value": expected, "tolerance": 0},
            max_tokens=40,
        ))
    return items


def gen_string_ops(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    length = {"t1": 6, "t2": 10, "t3": 16}[difficulty]
    items = []
    for i in range(count):
        word = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(length))
        if difficulty == "t1":
            expected = word[::-1]
            prompt = f"Reverse the string '{word}'. Respond with only the reversed string."
            grade = {"type": "exact", "value": expected}
        elif difficulty == "t2":
            position = rng.randint(1, length)
            expected = word[position - 1]
            prompt = (f"In the string '{word}', what is the character at position {position} "
                      "(1-indexed)? Respond with only that single character.")
            grade = {"type": "exact", "value": expected}
        else:
            indices = sorted(rng.sample(range(length), 4))
            expected = "".join(word[j] for j in indices)
            pos_text = "".join(str(j + 1) for j in indices)
            prompt = (f"In the string '{word}', take the characters at positions "
                      f"{', '.join(str(j+1) for j in indices)} (1-indexed), in that order, "
                      "and concatenate them. Respond with only the resulting 4 characters.")
            grade = {"type": "exact", "value": expected}
        items.append(_item(f"iq.string.{difficulty}.{i}", "string_ops", difficulty,
                           prompt, grade, max_tokens=60))
    return items


def gen_modular(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    bound = {"t1": 40, "t2": 300, "t3": 5000}[difficulty]
    exp_max = {"t1": 2, "t2": 4, "t3": 6}[difficulty]
    items = []
    for i in range(count):
        base = rng.randint(2, bound)
        exp = rng.randint(2, exp_max)
        mod = rng.choice([7, 9, 11, 13, 17, 23, 97])
        expected = pow(base, exp, mod)
        items.append(_item(
            f"iq.mod.{difficulty}.{i}", "modular", difficulty,
            f"What is {base}^{exp} mod {mod}? Respond with only the number.",
            {"type": "numeric_eq", "value": expected, "tolerance": 0},
            max_tokens=60,
        ))
    return items


def gen_date_math(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    days = {"t1": 5, "t2": 45, "t3": 400}[difficulty]
    items = []
    for i in range(count):
        start = dt.date(2024, 1, 1) + dt.timedelta(days=rng.randint(0, 600))
        delta = rng.randint(2, days)
        sign = rng.choice([1, -1])
        target = start + dt.timedelta(days=sign * delta)
        direction = "after" if sign > 0 else "before"
        items.append(_item(
            f"iq.date.{difficulty}.{i}", "date_math", difficulty,
            f"What date is exactly {delta} days {direction} {start.isoformat()}? "
            "Respond with only the date in YYYY-MM-DD format.",
            {"type": "regex_any", "value": [rf"\b{target.isoformat()}\b"]},
            max_tokens=60,
        ))
    return items


def gen_base_convert(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    bound = {"t1": 64, "t2": 255, "t3": 4095}[difficulty]
    items = []
    for i in range(count):
        value = rng.randint(8, bound)
        if difficulty == "t3":
            prompt = (f"Convert the hexadecimal number {value:x} to decimal. "
                      "Respond with only the decimal number.")
        else:
            prompt = (f"Convert the decimal number {value} to hexadecimal. "
                      "Respond with only the hexadecimal digits, uppercase, no 0x prefix.")
        expected = str(value) if difficulty == "t3" else format(value, "X")
        items.append(_item(
            f"iq.base.{difficulty}.{i}", "base_convert", difficulty, prompt,
            {"type": "exact", "value": expected}, max_tokens=40,
        ))
    return items


def gen_json_compliance(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    keys = {"t1": 3, "t2": 5, "t3": 7}[difficulty]
    items = []
    for i in range(count):
        fields: dict[str, Any] = {}
        names = rng.sample(["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta",
                            "theta", "iota", "kappa"], keys)
        for name in names:
            if rng.random() < 0.5:
                fields[name] = rng.randint(10, 99)
            else:
                fields[name] = "".join(rng.choice("abcdef") for _ in range(5))
        pairs = json.dumps(fields, ensure_ascii=False)[1:-1]
        items.append(_item(
            f"iq.json.{difficulty}.{i}", "json_compliance", difficulty,
            f"Return a single JSON object with exactly these key/value pairs: {pairs}. "
            "Output only the JSON object, nothing else.",
            {"type": "json_valid", "required_keys": list(fields.keys()), "fields": fields},
            max_tokens=250,
        ))
    return items


def gen_instruction_constraints(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    items = []
    for i in range(count):
        if difficulty == "t1":
            word_count = rng.choice([5, 7])
            theme = rng.choice(["animals", "colors", "cities"])
            prompt = (f"List exactly {word_count} {theme}, as a single line, separated by "
                      "commas, all lowercase, no trailing punctuation.")
            items.append(_item(
                f"iq.instr.{difficulty}.{i}", "instruction", difficulty, prompt,
                {"type": "regex_any", "value": [rf"^([a-z\u4e00-\u9fff]+, ){{{word_count-1}}}[a-z\u4e00-\u9fff]+$"]},
                max_tokens=120,
            ))
        elif difficulty == "t2":
            number = rng.randint(11, 40)
            expected = " ".join(str(n) for n in range(1, number + 1)) + " DONE"
            prompt = (f"Write the first {number} positive integers separated by single spaces, "
                      "then on the same line write the word DONE. Output nothing else.")
            items.append(_item(
                f"iq.instr.{difficulty}.{i}", "instruction", difficulty, prompt,
                {"type": "exact", "value": expected},
                max_tokens=400,
            ))
        else:
            target = rng.randint(3, 6)
            prompt = (f"Write exactly {target} sentences. Each sentence must be exactly 4 words long. "
                      "Output the sentences one per line, no numbering, no extra text.")
            line = r"\S+ \S+ \S+ \S+"
            pattern = rf"^(?:{line}{chr(10)}){{{target - 1}}}{line}$"
            items.append(_item(
                f"iq.instr.{difficulty}.{i}", "instruction", difficulty, prompt,
                {"type": "regex_any", "value": [pattern]},
                max_tokens=400,
            ))
    return items


def gen_logic(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    items = []
    sets = ["zorbs", "mittens", "glorks", "fuzzles", "blimps", "quarks"]
    props = ["blue", "round", "heavy", "shiny", "loud", "fuzzy"]
    for i in range(count):
        if difficulty == "t1":
            s = rng.choice(sets); p = rng.choice(props)
            prompt = (f"All {s} are {p}. We know that specific item X is a {s[:-1]}. "
                      f"Is X necessarily {p}? Respond with only YES or NO.")
            items.append(_item(f"iq.logic.{difficulty}.{i}", "logic", difficulty, prompt,
                               {"type": "regex_any", "value": [r"^yes$"]}, max_tokens=20))
        elif difficulty == "t2":
            a, b, c = rng.sample(sets, 3)
            prompt = (f"All {a} are {b}. No {b} are {c}. Consider an item that is a {a[:-1]}. "
                      f"Can it be a {c[:-1]}? Respond with only YES or NO.")
            items.append(_item(f"iq.logic.{difficulty}.{i}", "logic", difficulty, prompt,
                               {"type": "regex_any", "value": [r"^no$"]}, max_tokens=20))
        else:
            a, b, c = rng.sample(sets, 3)
            prompt = (f"Some {a} are {b}. All {b} are {c}. Which statement is necessarily true?\n"
                      f"A) Some {a} are {c}\nB) All {a} are {c}\nC) No {a} are {c}\n"
                      "Respond with only the letter.")
            items.append(_item(f"iq.logic.{difficulty}.{i}", "logic", difficulty, prompt,
                               {"type": "regex_any", "value": [r"^a$"]}, max_tokens=20))
    return items


def gen_code_trace(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    items = []
    for i in range(count):
        if difficulty == "t1":
            start = rng.randint(1, 9)
            add = rng.randint(2, 20)
            snippet = f"x = {start}\nx = x + {add}\nprint(x)"
            expected = start + add
        elif difficulty == "t2":
            n = rng.randint(4, 9)
            mult = rng.randint(2, 5)
            snippet = f"total = 0\nfor i in range(1, {n+1}):\n    total += i * {mult}\nprint(total)"
            expected = sum(idx * mult for idx in range(1, n + 1))
        else:
            words = ["" .join(rng.choice("abcdef") for _ in range(3)) for _ in range(5)]
            snippet = ("words = " + repr(words) + "\n"
                       "out = [w.upper() for w in words if w > 'b']\n"
                       "print(len(out), out[0] if out else '-')")
            filtered = [w.upper() for w in words if w > "b"]
            expected = f"{len(filtered)} {filtered[0] if filtered else '-'}"
        items.append(_item(
            f"iq.code.{difficulty}.{i}", "code_trace", difficulty,
            f"What does this Python program print? Respond with only the output.\n\n```python\n{snippet}\n```",
            {"type": "exact", "value": str(expected)}, max_tokens=120,
        ))
    return items


def gen_base64(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    length = {"t1": 6, "t2": 12, "t3": 20}[difficulty]
    items = []
    for i in range(count):
        text = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(length))
        encoded = base64.b64encode(text.encode()).decode()
        if difficulty == "t1":
            prompt = f"Decode this base64 string and output the decoded text only: {encoded}"
            grade = {"type": "exact", "value": text}
        else:
            prompt = (f"Encode the following string in standard base64 and output only the "
                      f"encoded result: {text}")
            grade = {"type": "exact", "value": encoded}
        items.append(_item(f"iq.b64.{difficulty}.{i}", "base64", difficulty, prompt,
                           grade, max_tokens=120))
    return items


def gen_needle(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    sentences = {"t1": 12, "t2": 30, "t3": 60}[difficulty]
    items = []
    vocab = ("the market opened flat. rain fell on the old bridge. a dog barked twice. "
             "ships passed the harbor. the clock struck nine. leaves drifted down. "
             "someone laughed upstairs. the lamp flickered once. bread cooled on the sill. "
             "a train whistled far away. the river carried leaves. wind moved the curtains. ").split(". ")
    for i in range(count):
        needle = f"{rng.randrange(1000, 9999)}-{rng.choice(['ALPHA','BETA','GAMMA','DELTA'])}"
        position = rng.randint(1, sentences)
        body: list[str] = []
        for j in range(1, sentences + 1):
            if j == position:
                body.append(f"The access code is {needle}.")
            body.append(rng.choice(vocab))
        text = " ".join(body)
        items.append(_item(
            f"iq.needle.{difficulty}.{i}", "needle", difficulty,
            f"Read the following text and report the access code hidden in it. "
            f"Respond with only the code.\n\n{text}",
            {"type": "exact", "value": needle}, max_tokens=60,
        ))
    return items


def gen_sequence(rng: random.Random, difficulty: str, count: int) -> list[dict]:
    items = []
    for i in range(count):
        if difficulty == "t1":
            start = rng.randint(2, 9); step = rng.randint(2, 9)
            seq = [start + k * step for k in range(5)]
            nxt = seq[-1] + step
        elif difficulty == "t2":
            a = rng.randint(2, 6); b = rng.randint(2, 6)
            seq = [a, b, a + b, a + 2 * b, 2 * a + 3 * b]
            nxt = seq[-1] + seq[-2]
        else:
            a = rng.randint(1, 4); ratio = rng.choice([2, 3])
            seq = [a * ratio ** k for k in range(5)]
            nxt = seq[-1] * ratio
        items.append(_item(
            f"iq.seq.{difficulty}.{i}", "sequence", difficulty,
            f"What is the next number in this sequence: {', '.join(map(str, seq))}? "
            "Respond with only the number.",
            {"type": "numeric_eq", "value": nxt, "tolerance": 0}, max_tokens=60,
        ))
    return items


GENERATORS = [
    ("arithmetic", gen_arithmetic),
    ("letter_count", gen_letter_count),
    ("string_ops", gen_string_ops),
    ("modular", gen_modular),
    ("date_math", gen_date_math),
    ("base_convert", gen_base_convert),
    ("json_compliance", gen_json_compliance),
    ("instruction", gen_instruction_constraints),
    ("logic", gen_logic),
    ("code_trace", gen_code_trace),
    ("base64", gen_base64),
    ("needle", gen_needle),
    ("sequence", gen_sequence),
]


def generate_items(difficulty: str, per_family: int, seed: int,
                   families: list[str] | None = None) -> list[dict[str, Any]]:
    """Generate a reproducible item set for one difficulty tier."""
    rng = random.Random(f"{seed}:{difficulty}")
    items: list[dict[str, Any]] = []
    for name, fn in GENERATORS:
        if families and name not in families:
            continue
        try:
            items.extend(fn(rng, difficulty, per_family))
        except Exception:
            continue
    return items
