"""Independent arithmetic oracle: generated prompts must match their answer key."""
import ast
import json
import operator
import random

import pytest

from aichecker.checks.iq_gen import gen_arithmetic, gen_json_compliance


def evaluate(node):
    if isinstance(node, ast.Expression):
        return evaluate(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -evaluate(node.operand)
    if isinstance(node, ast.BinOp):
        ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
        return ops[type(node.op)](evaluate(node.left), evaluate(node.right))
    raise AssertionError(f"Unexpected arithmetic node: {node!r}")


@pytest.mark.parametrize("difficulty", ["t1", "t2", "t3"])
@pytest.mark.parametrize("seed", [1, 42, 20240101, 20261205])
def test_arithmetic_prompt_matches_answer_key(difficulty, seed):
    for item in gen_arithmetic(random.Random(seed), difficulty, 30):
        expression = item["prompt"].split("Compute exactly: ")[1].split(". Respond")[0]
        expected = evaluate(ast.parse(expression, mode="eval"))
        assert item["grade"]["value"] == expected, item


@pytest.mark.parametrize("difficulty", ["t1", "t2", "t3"])
def test_json_prompt_contains_all_expected_values(difficulty):
    for item in gen_json_compliance(random.Random(42), difficulty, 30):
        pairs = item["prompt"].split("key/value pairs: ")[1].split(". Output")[0]
        assert json.loads("{" + pairs + "}") == item["grade"]["fields"]
        assert "**" not in pairs


def test_core_static_questions_use_strict_grading():
    from aichecker.checks.iq import CORE_FAMILIES, _static_items
    from aichecker.checks.grading import grade
    items = _static_items(list(CORE_FAMILIES), 6)
    assert items and all(item["grade"]["strict"] for item in items)
    numeric = next(item for item in items if item["grade"]["type"] == "numeric_eq")
    answer = numeric["grade"]["value"]
    assert grade(f"{answer} is wrong; the answer is -999999", numeric["grade"]).passed is False


@pytest.mark.parametrize("difficulty,answer", [("t1", "YES"), ("t2", "NO"), ("t3", "A")])
def test_logic_accepts_requested_case_without_accepting_extra_answers(difficulty, answer):
    from aichecker.checks.iq_gen import gen_logic
    from aichecker.checks.grading import grade
    item = gen_logic(random.Random(42), difficulty, 1)[0]
    assert grade(answer, item["grade"]).passed is True
    assert grade(answer.lower(), item["grade"]).passed is True
    assert grade(f"{answer} is wrong", item["grade"]).passed is False
