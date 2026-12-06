from __future__ import annotations

import asyncio
import random

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.fingerprint import FingerprintCheck
from aichecker.config import Config
from aichecker.models import ProbeResponse, TargetSpec, Usage
from aichecker.probes.numeric_fingerprint import (
    attribute,
    find_numeric_reference,
    generate_challenges,
    histogram_feature,
    ordered_block_feature,
    parse_number_group,
    usable,
)


def test_numeric_parser_keeps_the_longest_group_and_ignores_out_of_range_values():
    assert parse_number_group("3, 5, 999, 2") == [3, 5, 2]
    assert parse_number_group("1, 2abc3, 4") == [1, 2]
    assert parse_number_group("0 356 10") == [10]
    assert parse_number_group("-5 9") == [5, 9]


def test_numeric_challenges_use_distinct_lengths_and_a_high_count_in_first_batch():
    challenges = generate_challenges(random.Random(42))
    lengths = [item["expected_count"] for item in challenges]

    assert len(challenges) == 10
    assert len(set(lengths)) == 10
    assert all(292 <= length <= 360 for length in lengths)
    assert any(length >= 335 for length in lengths[:3])
    assert all(item["prompt"] for item in challenges)
    assert all("禁止调用或借助任何工具" in item["prompt"] for item in challenges)
    assert [item["id"] for item in challenges] == [f"numeric-{i}" for i in range(1, 11)]


def test_numeric_features_match_the_reference_dimensions_and_validity_floor():
    values = list(range(1, 356))

    assert len(histogram_feature(values)) == 355
    assert len(ordered_block_feature(values)) == 74
    assert usable(values[:196], 355, 80) is True
    assert usable(values[:195], 355, 80) is False


def test_bank_includes_the_supplied_deepseek_v41_flash_reference_and_softmax():
    reference = find_numeric_reference("deepseek-v4.1-flash-1017")
    assert reference is not None
    model, bank = reference
    assert model["id"] == "deepseek-v4.1-flash-1017"
    assert len(model["counts"]) == 355

    attribution = attribute([list(range(1, 356))] * 3, bank)
    assert len(attribution["Results"]) == 75
    assert abs(sum(item["prob"] for item in attribution["Results"]) - 1.0) < 1e-6
    assert attribution["UsedOutputs"] == 3


class NumericMock:
    def __init__(self):
        self.calls = []
        self.active = 0
        self.max_active = 0

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            count = int(req.tags["expected_count"])
            text = ", ".join(str((index % 355) + 1) for index in range(count))
            return ProbeResponse(ok=True, text=text,
                                 usage=Usage(prompt_tokens=20, completion_tokens=count))
        finally:
            self.active -= 1


def test_exact_bank_model_uses_bounded_batches_and_emits_numeric_attribution():
    client = NumericMock()
    cfg = Config({"checks": {}, "thresholds": {}})
    spec = TargetSpec(model="deepseek-v4.1-flash-1017", declared_family="deepseek")
    context = CheckContext(spec, client, cfg, store=None,
                           budget=Budget(20, 400_000), seed=17)

    result = asyncio.run(FingerprintCheck().run(context))

    assert result.metrics["numeric_attribution"] is True
    assert result.metrics["reference_model"] == "deepseek-v4.1-flash-1017"
    assert result.metrics["used_outputs"] >= 3
    assert 3 <= result.requests_used <= 10
    assert client.max_active <= 3
    assert result.metrics["results"]
    assert "不能单独证明" in result.metrics["limitation"]
