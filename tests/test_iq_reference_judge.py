from __future__ import annotations

import base64
import random

import pytest

from aichecker.checks import iq_reference as iq


def question(qid, answer, tags=(), maximum=None):
    if maximum is None:
        maximum = 10 if qid in {"Q1", "Q2", "Q3", "Q5"} else 12
    return {"id": qid, "answer": str(answer), "max_score": maximum, "tags": list(tags)}


def assert_grade(item, text, earned, half=False, tags=()):
    result = iq.judge_reference_answer(text, item)
    assert (result.earned, result.half, result.tags) == (earned, half, tags)
    assert iq.grade_reference_answer(text, item) == (earned, result.normalized, half)
    return result


@pytest.mark.parametrize("text, slot", [
    ("reason 123\n最终答案: 21", "21"),
    ("最终答案: 29\n**最后答案：二十一。**", "二十一"),
    ("本题答案： 21，", "21"),
    ("答案: 21", "21"),
    ("FINAL ANSWER: 21", "21"),
    ("The answer is: 21", "21"),
    ("```text\n## 最终答案: `21`\n```", "21"),
    ("最终答案: 21\nFinal answer:\n29", ""),
    ("plain 21", ""),
    ("答案=21", ""),
])
def test_last_slot_markdown_and_line_boundaries(text, slot):
    actual, tail = iq.extract_answer(text)
    assert actual == slot
    assert tail == iq.strip_markdown(text)[-2000:]


def test_chain_tail_is_unicode_characters_not_bytes_and_slot_is_not_truncated():
    text = "最终答案: 21\n" + "汉😀" * 1200
    slot, tail = iq.extract_answer(text)
    assert slot == "21"
    assert tail == "汉😀" * 1000
    assert_grade(question("Q6", 21), text, 12)
    assert_grade(question("Q6", 21), "21\n" + "汉😀" * 1200, 0)


@pytest.mark.parametrize("text", [
    "最终答案: 21", "最后答案: 21", "本题答案: 二十一", "21颗", "二十一颗",
    "reason 29\n21", "不是29而是21", "并非29，最终为21", "最终答案: 21 (9+12)",
    "最终答案:\n21", "最终答案: 没有数字\n21",
])
def test_numeric_correct_answers_and_reference_tail_fallback(text):
    assert_grade(question("Q6", 21), text, 12)


@pytest.mark.parametrize("text", [
    "reason 21\n最终答案: 29", "最终答案: 21\nFinal answer: 20",
    "21 then 22", "not enough information", "最终答案: 20", "最终答案: 22",
])
def test_wrong_final_or_nearby_numbers_do_not_get_generic_partial_credit(text):
    result = iq.judge_reference_answer(text, question("Q6", 21))
    assert result.earned != 12
    if "29" not in text:
        assert result.earned == 0 and not result.half


@pytest.mark.parametrize("text, value", [
    ("最终答案: 两", "2"), ("最终答案: 十", "10"), ("最终答案: 十九", "19"),
    ("最终答案: 九十九", "99"), ("最终答案: 零", "0"),
    ("最终答案: -12", "-12"), ("最终答案: 1,234", "1234"),
    ("最终答案: 1，234", "1234"), ("最终答案: 2 1", "21"),
    ("最终答案: 不是12而非13，21", "21"),
])
def test_integer_parsing_rules(text, value):
    result = assert_grade(question("Q1", value), text, 10)
    assert result.normalized == value


def test_arabic_precedence_over_chinese_and_first_slot_last_tail():
    assert_grade(question("Q1", 21), "最终答案: 二十一 (9+12)", 0)
    assert_grade(question("Q1", 21), "最终答案: 21 (9+12)", 10)
    assert_grade(question("Q1", 12), "21 (9+12)", 10)
    assert_grade(question("Q1", 21), "1/21", 10)  # slotless last-number rule
    assert_grade(question("Q1", 21), "最终答案: 1/21", 0)


@pytest.mark.parametrize("text", ["1/3", "2/6", "0.3333", "33.33%", r"$\frac{1}{3}$",
                                 "最终答案: 不是1/2，而是1/3"])
def test_probability_equivalence(text):
    assert_grade(question("Q4", "1/3", ["实例:bayes-carrier-k1"]), text, 12)


def test_probability_tolerance_and_reference_representation_precedence():
    item = question("Q4", "1/3", ["实例:bayes-carrier-k1"])
    assert_grade(item, "最终答案: 0.3338", 12)
    assert_grade(item, "最终答案: 0.3339", 0)
    assert_grade(item, "reason 1/2 then 1/3", 12)
    assert_grade(item, "最终答案: 1/2 then 1/3", 0, tags=("忽略贝叶斯",))
    assert_grade(item, "reason 0.2 then 0.3333", 12)
    assert_grade(item, "最终答案: 0.2 then 0.3333", 0)
    # Fractions win over percentages/decimals, even when the latter are later.
    assert_grade(item, "reason 1/2 then 33.33%", 0, tags=("忽略贝叶斯",))
    assert_grade(item, "reason 1/3 then 50%", 12)
    assert_grade(item, "最终答案: 0/0 then 33.33%", 12)
    assert_grade(item, "最终答案: 4 then 0.3333", 12)  # invalid slot probability -> tail
    assert_grade(item, "最终答案: no numeric result", 0)
    assert_grade(item, "最终答案: 0/0", 0)


@pytest.mark.parametrize("instance, answer, trap, tag", [
    ("bayes-carrier-k1", "1/3", "1/2", "忽略贝叶斯"),
    ("bayes-carrier-k2", "1/5", "1/2", "忽略贝叶斯"),
    ("bayes-carrier-k3", "1/9", "1/2", "忽略贝叶斯"),
    ("bayes-son-k1", "1/6", "1/4", "忽略贝叶斯"),
    ("bayes-son-k2", "1/10", "1/4", "忽略贝叶斯"),
    ("bayes-son-k3", "1/18", "1/4", "忽略贝叶斯"),
    ("obligate-son-k2", "1/2", "1/10", "忽略必为携带者"),
    ("obligate-child-k3", "1/4", "1/36", "忽略必为携带者"),
])
def test_all_genetics_cases(instance, answer, trap, tag):
    item = question("Q4", answer, [f"实例:{instance}"])
    assert_grade(item, f"最终答案: {answer}", 12)
    assert_grade(item, f"最终答案: {trap}", 0, tags=(tag,))


@pytest.mark.parametrize("qid, answer, metadata, correct, trap, earned, half, tag", [
    ("Q1", "3", [], "3", "2", 0, False, None),
    ("Q2", "20", ["实例:9,8,7,7,6"], "20", "19", 0, False, "忽略不可拆分"),
    ("Q2", "20", ["实例:9,8,7,7,6"], "20", "21", 5, True, "贪心次优"),
    ("Q2", "20", ["实例:9,8,7,7,6"], "20", "22", 0, False, None),
    ("Q3", "578", ["实例:5,7,9:3,4,2:300:263"], "578", "263", 0, False, "忽略下界"),
    ("Q5", "7", ["实例:3:47:24:5"], "7", "5", 0, False, "忽略禁区"),
    ("Q5", "7", ["实例:3:47:24:5"], "7", "6", 0, False, None),
    ("Q6", "21", [], "21", "29", 6, True, "替代建模"),
    ("Q7", "5", ["实例:2,2,2:2"], "5", "6", 6, True, "替代建模"),
    ("Q7", "5", ["实例:2,2,2:2"], "5", "4", 0, False, None),
    ("Q8", "14", ["库存:4,4,4:4,4,4"], "14", "17", 6, True, "替代建模"),
    ("Q8", "14", ["库存:4,4,4:4,4,4"], "14", "21", 0, False, "疑似套用经典答案"),
    ("Q9", "11", ["实例:1,3,7,11"], "11", "21", 0, False, "忽略定向支架"),
    ("Q9", "11", ["实例:1,3,7,11"], "11", "10", 0, False, None),
    ("vision", "42", [], "42", "44", 6, True, "读数误差"),
])
def test_per_question_full_partial_and_zero_rules(qid, answer, metadata, correct, trap, earned, half, tag):
    item = question(qid, answer, metadata)
    assert_grade(item, f"最终答案: {correct}", item["max_score"])
    assert_grade(item, f"最终答案: {trap}", earned, half, (tag,) if tag else ())


def test_solver_and_tag_precedence_over_canonical_numeric_fallback():
    # The solver wins first; a trap must not be rescued by a mismatched stored key.
    assert_grade(question("Q6", 29), "21", 12)
    assert_grade(question("Q6", 29), "29", 6, True, ("替代建模",))
    assert_grade(question("Q8", 21, ["库存:4,4,4:4,4,4"]), "21", 0, tags=("疑似套用经典答案",))
    # Full wins before the formula when a degenerate/hand-built case agrees.
    assert_grade(question("Q7", 6, ["实例:7,7,7:2"]), "6", 12)
    # Unknown IDs return zero without the published-number rescue.
    assert_grade(question("unknown", 21), "21", 0)


def test_numeric_rescue_missing_metadata_wrong_slots_and_custom_maxima():
    item = question("Q7", 5, ["实例:malformed"])
    assert_grade(item, "reason 7\n5", 12)
    assert_grade(item, "reason 5\n最终答案: 7", 0)
    assert_grade(item, "reason 5\nNo conclusion", 0)
    assert_grade(question("Q1", "2.5"), "最终答案: 2.5", 10)
    assert_grade(question("Q1", 2, maximum=0), "2", 10)
    assert_grade(question("Q6", 21, maximum=15), "29", 7, True, ("替代建模",))
    assert_grade(question("Q9", "invalid"), "10", 12)
    assert_grade(question("Q9", 10), "17", 0, tags=("忽略定向支架",))
    assert_grade(question("Q4", "invalid", ["实例:bayes-carrier-k1"]), "1/2", 0)


@pytest.mark.parametrize("qid, metadata, wrong", [
    ("Q2", ["实例:oops"], "21"),
    ("Q3", ["实例:x:y:z:oops"], "263"),
    ("Q5", ["实例:x"], "5"),
    ("Q7", ["实例:2,2,bad:2"], "6"),
    ("Q8", ["库存:bad"], "20"),
])
def test_malformed_instance_tags_fail_without_crashing(qid, metadata, wrong):
    assert_grade(question(qid, 999, metadata), wrong, 0)


@pytest.mark.parametrize("text, expected", [("no number", False), ("二十一", True),
                                           ("最终答案: none\n2", True), ("0", True)])
def test_numeric_answer_helper(text, expected):
    assert iq.numeric_answer(text) is expected


def test_url_encoder_preserves_only_ascii_letters_and_newlines():
    assert iq._encode("Az 09,+/-_~\nB", "url") == "Az%20%30%39%2C%2B%2F%2D%5F%7E\nB"
    assert iq.balanced_encodings(None, 5) == ["url", "hex", "base64", "url", "hex"]
    assert sorted(iq.balanced_encodings(random.Random(5), 9)) == sorted(["url", "hex", "base64"] * 3)


@pytest.mark.parametrize("mode, width", [("hex", 32), ("base64", 24)])
def test_line_oriented_encoding_has_independent_short_lines(mode, width):
    core = "  A short line  \n\n" + "alpha beta gamma delta " * 5 + "\n" + "X" * 40
    prompt = iq.format_encoded_prompt("Context 12+3.", core, mode)
    assert "[URL]\nContext%20%31%32%2B%33%2E\n[/URL]" in prompt
    encoded = prompt.split(f"[{mode.upper()}]\n", 1)[1].split(f"\n[/{mode.upper()}]", 1)[0]
    lines = [bytes.fromhex(line).decode() if mode == "hex" else base64.b64decode(line, validate=True).decode()
             for line in encoded.splitlines()]
    assert lines[0] == "A short line" and lines[-1] == "X" * 40
    assert all(len(line) <= width for line in lines[:-1])
    assert " ".join(iq.decode_prompt(prompt).split()) == " ".join(("Context 12+3. " + core).split())
    if mode == "hex":
        assert all(len(byte) == 2 and byte.upper() == byte for line in encoded.splitlines() for byte in line.split())


def test_wrapper_defaults_custom_tail_and_decoder_block_rules():
    assert iq.format_encoded_prompt("", "A 1", "invalid", "custom").endswith("[/URL]\ncustom")
    assert iq.decode_prompt("[URL]\nA+B%20C\n[/URL]") == "A+B C"  # PathUnescape, not form decoding
    assert iq.decode_prompt("[URL]\nA\n[/HEX]") == "A"  # any closing marker flushes, as in reference
    assert iq.decode_prompt("[URL]\nA\n[/URL]\n[HEX]\n42") == "A"  # incomplete block not flushed
    assert iq.decode_prompt("[URL]\nignore\n[HEX]\n42\n[/HEX]") == "B"
    assert iq.decode_prompt("[URL]\n\n[/URL]") == ""


@pytest.mark.parametrize("prompt", ["no wrapper", "[URL]\nA", "[URL]\n%ZZ\n[/URL]",
                                    "[HEX]\nGG\n[/HEX]", "[HEX]\n0\n[/HEX]",
                                    "[HEX]\n4\t1\n[/HEX]", "[BASE64]\n%%%\n[/BASE64]",
                                    "[BASE64]\nQQ\n[/BASE64]"])
def test_decoder_rejects_bad_payloads(prompt):
    with pytest.raises(ValueError):
        iq.decode_prompt(prompt)


def test_generation_encoding_rejects_non_ascii_input():
    with pytest.raises(UnicodeEncodeError):
        iq.format_encoded_prompt("", "中文", "url")
