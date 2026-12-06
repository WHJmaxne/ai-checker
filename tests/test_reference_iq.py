from __future__ import annotations

import asyncio
import base64
import random
import re
from collections import deque
from itertools import product
from urllib.parse import unquote

import pytest

from aichecker.checks import iq_reference as reference
from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.iq import IQCheck, _score_reference_items
from aichecker.checks.iq_reference import (
    decode_prompt, generate_reference_items, grade_reference_answer,
    judge_reference_answer,
)
from aichecker.config import Config
from aichecker.models import CheckStatus, ProbeResponse, TargetSpec


def decode_item(item):
    # Independent wrapper reader: decoding a whole Base64 block would be wrong.
    blocks = re.findall(r"\[(URL|HEX|BASE64)\]\n(.*?)\n\[/\1\]", item["prompt"], re.S)
    assert blocks
    decoded = []
    for mode, payload in blocks:
        for line in payload.splitlines():
            if mode == "URL":
                decoded.append(unquote(line))
            elif mode == "HEX":
                decoded.append(bytes.fromhex(line).decode("ascii"))
            else:
                decoded.append(base64.b64decode(line, validate=True).decode("ascii"))
    text = "\n".join(decoded)
    assert decode_prompt(item["prompt"]) == text
    return text


def instance(item):
    return next(tag.removeprefix("实例:") for tag in item["tags"] if tag.startswith("实例:"))


def normalized_prompt(item):
    return " ".join(decode_item(item).split())


def test_reference_iq_paper_has_nine_encoded_questions_and_100_points():
    items = generate_reference_items(random.Random(20261206))
    assert [item["id"] for item in items] == [f"Q{i}" for i in range(1, 10)]
    assert [item["max_score"] for item in items] == [10, 10, 10, 12, 10, 12, 12, 12, 12]
    assert [item["limit_sec"] for item in items] == [90] * 5 + [120] * 3 + [75]
    assert sum(item["max_score"] for item in items) == 100
    assert {mode: sum(item["encoding"] == mode for item in items)
            for mode in ("url", "hex", "base64")} == {"url": 3, "hex": 3, "base64": 3}
    assert len({item["family"] for item in items}) == 9
    for item in items:
        assert decode_item(item).isascii()
        assert item["prompt"].endswith(reference.ANSWER_TAIL)
        assert judge_reference_answer(f"**最终答案: {item['answer']}**", item).earned == item["max_score"]
        assert grade_reference_answer(item["answer"], item)[0] == item["max_score"]
    assert generate_reference_items(random.Random(20261206)) == items
    assert generate_reference_items() == generate_reference_items()


def truth_solutions(item):
    prompt = normalized_prompt(item)
    required = int(re.search(r"Exactly ([23]) statements", prompt).group(1))
    statements = dict((int(speaker), text) for speaker, text in re.findall(r"([1-5]): ([^.]+)\.", prompt))
    assert len(statements) == 5

    def solve(thief, speaker, cache, visiting):
        assert speaker not in visiting, "cyclic truth reference"
        if speaker in cache:
            return cache[speaker]
        visiting = visiting | {speaker}
        statement = statements[speaker]
        numbers = list(map(int, re.findall(r"[1-5]", statement)))
        if "thief" in statement:
            result = thief not in numbers if "not" in statement else thief in numbers
        elif "Both" in statement:
            result = all(not solve(thief, person, cache, visiting) for person in numbers)
        else:
            result = solve(thief, numbers[0], cache, visiting)
            if "lies" in statement:
                result = not result
        cache[speaker] = result
        return result

    return [thief for thief in range(1, 6)
            if sum(solve(thief, speaker, {}, set()) for speaker in statements) == required]


def independent_distance(start, target, forbidden=()):
    queue = deque([(start, 0)])
    seen = {start, *forbidden}
    while queue:
        value, steps = queue.popleft()
        if value == target:
            return steps
        for candidate in (value - 1, value + 1, 2 * value):
            if 0 <= candidate <= 200 and candidate not in seen:
                seen.add(candidate)
                queue.append((candidate, steps + 1))
    return -1


def brute_candy(circle, star):
    # Enumerate feasible draws by flavor, not the production exclusion formula.
    options = []
    for stocks in (circle, star):
        by_total = {}
        for draws in product(*(range(count + 1) for count in stocks)):
            by_total.setdefault(sum(draws), set()).add((draws[0] > 0, draws[1] > 0))
        options.append(by_total)
    valid = []
    for c, first in options[0].items():
        for s, second in options[1].items():
            if all((ca and sp) or (cp and sa) for ca, cp in first for sa, sp in second):
                valid.append(c + s)
    return min(valid, default=-1)


def test_generated_constraints_answers_and_traps_across_seeds():
    genetic_instances, bridge_instances = set(), set()
    for seed in range(40):
        items = generate_reference_items(random.Random(seed))
        assert truth_solutions(items[0]) == [int(items[0]["answer"])]

        jobs = list(map(int, instance(items[1]).split(",")))
        assert len(jobs) in (5, 6) and all(5 <= job <= 14 for job in jobs)
        optimum = min(max(sum(job for job, side in zip(jobs, assignment) if side),
                          sum(job for job, side in zip(jobs, assignment) if not side))
                      for assignment in product((0, 1), repeat=len(jobs)))
        assert int(items[1]["answer"]) == optimum
        assert (sum(jobs) + 1) // 2 < optimum < reference.lpt_schedule(jobs)
        assert ", ".join(map(str, jobs)) in normalized_prompt(items[1])

        moduli_text, residues_text, lower_text, base_text = instance(items[2]).split(":")
        moduli, residues = tuple(map(int, moduli_text.split(","))), tuple(map(int, residues_text.split(",")))
        lower, base = int(lower_text), int(base_text)
        answer = int(items[2]["answer"])
        assert moduli in reference._CRT_MODULI
        assert base < lower < answer
        assert all(answer % m == r for m, r in zip(moduli, residues))
        assert not any(all(n % m == r for m, r in zip(moduli, residues)) for n in range(lower + 1, answer))
        assert f"N > {lower}" in normalized_prompt(items[2])

        genetic_instances.add(instance(items[3]))
        case = reference._GENETICS_CASES[instance(items[3])]
        assert items[3]["answer"] == case["answer"]
        assert " ".join(case["core"].split()) in normalized_prompt(items[3])
        assert judge_reference_answer(case["trap"], items[3]).tags == (case["trap_tag"],)

        start, target, blocked, baseline = map(int, instance(items[4]).split(":"))
        answer = int(items[4]["answer"])
        assert 2 <= start <= 5 and 35 <= target <= 75
        assert baseline == independent_distance(start, target)
        assert answer == independent_distance(start, target, [blocked]) > baseline
        assert 5 <= baseline <= 8 and answer <= 10
        all_detours = [independent_distance(start, target, [node])
                       for node in range(3, target + 5) if node not in (start, target)]
        if any(baseline + 2 <= distance <= 10 for distance in all_detours):
            assert answer >= baseline + 2

        assert items[5]["answer"] == "21"
        assert "7 apple, 9 peach, 8 melon" in normalized_prompt(items[5])
        counts_text, pairs_text = instance(items[6]).split(":")
        counts, pairs = list(map(int, counts_text.split(","))), int(pairs_text)
        worst = max(sum(draws) for draws in product(*(range(count + 1) for count in counts))
                    if sum(count // 2 for count in draws) < pairs) + 1
        assert int(items[6]["answer"]) == worst != 2 * pairs + len(counts) - 1
        assert sum(count // 2 for count in counts) >= pairs

        circle, star = reference._variant_stock(items[7])
        assert all(4 <= value <= 10 for value in (*circle, *star))
        assert int(items[7]["answer"]) == brute_candy(circle, star) != 21
        times = tuple(map(int, instance(items[8]).split(",")))
        bridge_instances.add(times)
        assert times in reference._BRIDGE_TIMES
        assert sum(times[:3]) <= times[3] == int(items[8]["answer"])
        assert "fixed stand" in normalized_prompt(items[8])
    assert genetic_instances == set(reference._GENETICS_CASES)
    assert bridge_instances == set(reference._BRIDGE_TIMES)


def test_solver_known_cases_and_edge_cases():
    assert reference.solve_schedule([9, 8, 7, 7, 6]) == 20
    assert reference.lpt_schedule([9, 8, 7, 7, 6]) == 21
    assert reference.solve_schedule([]) == 0
    assert reference.solve_crt((5, 7, 9), (3, 4, 2), 300) == (578, 263)
    assert reference.solve_crt((5, 7, 9), (3, 4, 2), 263) == (578, 263)
    assert reference.solve_forbid_steps(3, 47) == 5
    assert reference.solve_forbid_steps(3, 47, [24]) == 7
    assert reference.solve_forbid_steps(3, 47, [3]) == -1
    assert reference.solve_forbid_steps(3, 47, [47]) == -1
    assert reference.solve_forbid_steps(3, 3) == 0
    assert reference.solve_forbid_steps(0, 2, [1]) == -1
    assert reference.solve_candy((7, 9, 8), (7, 6, 4)) == brute_candy((7, 9, 8), (7, 6, 4)) == 21
    assert reference.blind_candy_answer((7, 9, 8), (7, 6, 4)) == 29
    assert reference.solve_candy((0, 0, 0), (0, 0, 0)) == -1
    assert reference.solve_socks([2, 2, 2], 2) == 5
    assert [reference.bridge_carry_back_answer(times) for times in reference._BRIDGE_TIMES] == [17, 21, 19, 24, 22]


class FallbackRandom:
    """Valid draws chosen to exhaust the bounded generator searches."""

    def shuffle(self, values):
        pass

    def randint(self, lower, upper):
        return lower

    def randrange(self, *args):
        return 1 if len(args) == 2 else 0

    def choice(self, values):
        return values[0]

    def sample(self, values, count):
        return list(values)[:count]


def test_generation_fallbacks_are_verified_and_tagged(monkeypatch):
    rng = FallbackRandom()
    logic = reference._truth_logic(rng)
    item = {"prompt": reference.format_encoded_prompt(logic["setup"], logic["core"], "url")}
    assert truth_solutions(item) == [int(logic["answer"])] == [1]
    assert reference._two_ovens(rng)["answer"] == "20"
    assert reference._modular(rng)["answer"] == "578"
    monkeypatch.setattr(reference, "solve_forbid_steps", lambda *args: 4)
    path = reference._forbidden_path(rng)
    assert "实例:3:47:24:4" in path["tags"]
    # The real solver was verified above; this checks the bounded fallback branch.
    # Stock 7 for each color makes the textbook formula exact, forcing rejection.
    monkeypatch.setattr(rng, "randint", lambda lower, upper: 7 if upper == 7 else lower)
    socks = reference._sock_pairs(rng)
    assert socks["degenerate"] is True
    assert socks["answer"] == "5"


@pytest.mark.parametrize("results, expected", [
    ([], (0, 0)),
    ([{"score": 0, "max_score": 0}], (0, 0)),
    ([{"score": 10, "max_score": 10}, {"score": 5, "max_score": 10, "half_credit": True},
      {"score": 0, "max_score": 80, "state": "missing"}], (10, 5)),
    ([{"score": 1, "max_score": 8}], (13, 0)),
    ([{"score": 5, "max_score": 8}], (63, 0)),
    ([{"score": 5, "max_score": 10, "half_credit": True}], (0, 5)),
])
def test_reference_scoring_uses_all_maxima_excludes_half_and_rounds_like_go(results, expected):
    assert _score_reference_items(results) == expected


class FakeIQClient:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    async def chat(self, request, recorder=None):
        self.calls.append(request)
        reply = self.replies[request.purpose]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, ProbeResponse):
            return reply
        return ProbeResponse(ok=True, text=reply)


def context(client, cfg=None, seed=91):
    return CheckContext(TargetSpec(model="local-fixture"), client,
                        Config({"checks": {"iq": cfg or {}}}), store=None,
                        budget=Budget(100, 100_000), seed=seed)


def test_iq_check_integration_preserves_tags_points_and_missing_denominator():
    seed = 91
    items = generate_reference_items(random.Random(seed))
    replies = {f"iq:{item['id']}": f"最终答案: {item['answer']}" for item in items}
    jobs = list(map(int, instance(items[1]).split(",")))
    replies["iq:Q2"] = str(reference.lpt_schedule(jobs))
    replies["iq:Q3"] = instance(items[2]).split(":")[-1]
    replies["iq:Q5"] = ProbeResponse(ok=False, error="offline fixture", error_kind="network")
    replies["iq:Q6"] = "最终答案: 29"
    replies["iq:Q8"] = RuntimeError("fixture exception")
    client = FakeIQClient(replies)
    result = asyncio.run(IQCheck().run(context(client, seed=seed)))
    # 9 questions; the transient network failure on Q5 is retried once, so the
    # wire-level call count is 10 while the paper still has 9 items.
    assert len(client.calls) == 10
    assert result.score == 46
    assert result.metrics["max_score"] == 100
    assert result.metrics["half_credit_points_excluded"] == 11
    assert result.metrics["missing"] == 2
    rows = {row["id"]: row for row in result.metrics["per_question"]}
    assert rows["Q2"]["tags"] == ["贪心次优"]
    assert rows["Q3"]["tags"] == ["忽略下界"]
    assert rows["Q6"]["tags"] == ["替代建模"]
    assert rows["Q8"]["error_kind"] == "probe_exception"
    for item, row in zip(items, result.metrics["items"]):
        assert row["question_tags"] == item["tags"]
        assert row["limit_sec"] == item["limit_sec"]
        assert row["prompt"] == item["prompt"]


def test_iq_check_uses_per_question_limits(monkeypatch):
    import aichecker.checks.iq as iq

    items = generate_reference_items(random.Random(91))
    client = FakeIQClient({f"iq:{item['id']}": item["answer"] for item in items})
    limits = []

    async def fake_wait_for(awaitable, timeout):
        limits.append(timeout)
        return await awaitable

    monkeypatch.setattr(iq.asyncio, "wait_for", fake_wait_for)
    result = asyncio.run(IQCheck().run(context(client)))
    assert limits == [90] * 5 + [120] * 3 + [75]
    assert result.status == CheckStatus.PASS
    assert result.score == 100


def test_iq_timeouts_cancel_locally_and_release_budget(monkeypatch):
    import aichecker.checks.iq as iq

    items = generate_reference_items(random.Random(91))
    for item in items:
        item["limit_sec"] = 0.001
    monkeypatch.setattr(iq, "generate_reference_items", lambda rng: items)

    class SlowClient:
        def __init__(self):
            self.cancelled = 0

        async def chat(self, request, recorder=None):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise

    client = SlowClient()
    ctx = context(client)
    result = asyncio.run(IQCheck().run(ctx))
    assert client.cancelled == 9
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.metrics["missing"] == 9
    assert all(row["error_kind"] == "timeout" for row in result.metrics["items"])
    assert ctx.budget.reserved_tokens == 0
    assert ctx.budget.used_requests == 9


def test_iq_all_missing_keeps_full_paper_and_no_capability_verdict():
    client = FakeIQClient({f"iq:Q{i}": ProbeResponse(ok=False, error="offline") for i in range(1, 10)})
    result = asyncio.run(IQCheck().run(context(client)))
    # Nothing was answered: report "unfinished" (with the upstream cause) rather
    # than a content verdict. The full 9-question paper is still recorded.
    assert result.status == CheckStatus.ERROR
    assert result.score is None
    assert result.error == "upstream_unavailable"
    assert "probe_failures" in result.metrics
    assert result.metrics["score"] == 0 and result.metrics["max_score"] == 100
    assert result.metrics["missing"] == 9


@pytest.mark.parametrize("mode", ["core", "extended", "full", "legacy", None])
def test_explicit_legacy_configuration_keeps_existing_grading(monkeypatch, mode):
    import aichecker.checks.iq as iq

    fixture = {"id": "legacy-fixture", "family": "arithmetic", "difficulty": "t1",
               "prompt": "What is 2+2?", "grade": {"type": "exact", "value": "4", "strict": True}}
    monkeypatch.setattr(iq, "generate_items", lambda *args: [fixture])
    monkeypatch.setattr(iq, "generate_reference_items", lambda *args: pytest.fail("reference mode selected"))
    cfg = {"families": ["arithmetic"], "items_per_family": {"t1": 1, "t2": 0, "t3": 0},
           "include_static": False}
    if mode:
        cfg["mode"] = mode
    client = FakeIQClient({"iq:legacy-fixture": "4"})
    result = asyncio.run(IQCheck().run(context(client, cfg)))
    assert result.status == CheckStatus.PASS and result.score is None
    assert result.metrics["mode"] == (mode or "core")
    assert result.metrics["completed_items"] == ["legacy-fixture"]
    assert len(client.calls) == 1
