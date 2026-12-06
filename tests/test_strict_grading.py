from __future__ import annotations

import json
import random
import re

from aichecker.checks.grading import grade
from aichecker.checks.iq import CORE_FAMILIES
from aichecker.checks.iq_gen import (
    gen_instruction_constraints,
    gen_json_compliance,
    gen_logic,
    generate_items,
)


def test_strict_numeric_requires_one_unambiguous_answer():
    spec = {"type": "numeric_eq", "value": 42, "strict": True}

    assert grade("42", spec).passed is True
    assert grade("42 is wrong; the answer is 17", spec).passed is False
    assert grade("I considered 17. FINAL: 42.", spec).passed is True
    assert grade("FINAL: 17; FINAL: 42", spec).passed is False


def test_legacy_numeric_mode_remains_available():
    # Older items that deliberately allow explanations can omit strict or set it false.
    assert grade("The answer is 17, or maybe 42.",
                 {"type": "numeric_eq", "value": 42}).passed is True
    assert grade("The answer is 17, or maybe 42.",
                 {"type": "numeric_eq", "value": 42, "strict": False}).passed is True


def test_strict_regex_requires_the_answer_to_match_whole_response():
    item = gen_logic(random.Random(7), "t3", 1)[0]
    spec = item["grade"]

    assert spec["strict"] is True
    assert grade("A", spec).passed is True
    assert grade("B; option A is not necessarily true", spec).passed is False


def test_strict_json_requires_exact_keys_and_types():
    item = gen_json_compliance(random.Random(42), "t1", 1)[0]
    fields = item["grade"]["fields"]
    strict_spec = item["grade"]
    valid = json.dumps(fields)
    assert grade(valid, strict_spec).passed is True

    with_extra = dict(fields, extra="not requested")
    assert grade(json.dumps(with_extra), strict_spec).passed is False
    assert grade(f"Answer: {valid}", strict_spec).passed is False
    assert grade(f"```json\n{valid}\n```", strict_spec).passed is False

    bool_spec = {"type": "json_valid", "required_keys": ["value"],
                 "fields": {"value": 1}, "strict": True}
    assert grade('{"value": true}', bool_spec).passed is False
    assert grade('{"value": 1}', bool_spec).passed is True


def test_strict_t3_instruction_enforces_four_word_sentences_on_separate_lines():
    item = gen_instruction_constraints(random.Random(4), "t3", 1)[0]
    target = int(re.search(r"exactly (\d+) sentences", item["prompt"]).group(1))
    correct = "\n".join(["one two three four"] * target)
    wrong = " ".join(["one two three four"] * target)

    assert grade(correct, item["grade"]).passed is True
    assert grade(wrong, item["grade"]).passed is False


def test_generated_core_iq_items_are_strict_by_default():
    items = [item for difficulty in ("t1", "t2", "t3")
             for item in generate_items(difficulty, 1, seed=123,
                                        families=list(CORE_FAMILIES))]
    assert items
    assert all(item["grade"].get("strict") is True for item in items)


def test_instruction_sequence_does_not_pass_when_middle_numbers_are_missing():
    item = gen_instruction_constraints(random.Random(1), "t2", 1)[0]
    requested_count = int(re.search(r"first (\d+) positive integers", item["prompt"]).group(1))
    short_wrong_answer = f"1 2 3 {requested_count} DONE"

    assert item["grade"]["type"] == "exact"
    assert grade(short_wrong_answer, item["grade"]).passed is False
    assert grade(item["grade"]["value"], item["grade"]).passed is True


def test_strict_exact_preserves_case_while_legacy_exact_does_not():
    assert grade("ABC", {"type": "exact", "value": "abc"}).passed is True
    assert grade("ABC", {"type": "exact", "value": "abc", "strict": True}).passed is False
