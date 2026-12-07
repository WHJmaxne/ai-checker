from __future__ import annotations

from copy import deepcopy

import pytest

from aichecker.engine.reporting import public_result
from aichecker.models import Protocol, Usage
from aichecker.probes.cache_metrics import cache_accounting
from aichecker.probes.usage import reported_input


def run154_metrics():
    """Sanitized counters from run 154, not its payload or target credentials."""
    return {
        "protocol": "anthropic_messages", "round_count": 6,
        "continuity": "confirmed", "first_read_round": 2,
        "rounds": [
            {"round": turn, "attempted": True, "ok": True,
             "prompt_tokens": 4, "cache_read_tokens": 0 if turn == 1 else 8660,
             "cache_creation_tokens": creation, "local_method": "estimate",
             "local_prompt_tokens": 3438 + (turn - 1) * 21}
            for turn, creation in enumerate([8660, 31, 62, 94, 125, 156], 1)
        ],
    }


def openai_metrics():
    return {
        "protocol": "openai_chat", "round_count": 3,
        "continuity": "confirmed", "first_read_round": 2,
        "rounds": [
            {"round": turn, "ok": True, "prompt_tokens": full,
             "cache_read_tokens": read, "cache_creation_tokens": None}
            for turn, full, read in [(1, 3965, 0), (2, 3985, 3840), (3, 4005, 3968)]
        ],
    }


def test_run154_normal_anthropic_caching_is_zero_injection():
    metrics = run154_metrics()
    original = deepcopy(metrics)
    result = cache_accounting(metrics)
    assert result["complete"]
    assert result["injection_percent"] == 0
    assert result["reported_read_tokens"] == 43300
    assert result["reported_write_tokens"] == 9128
    assert result["comparable_input_tokens"] == 52452
    assert result["abnormal_read_tokens"] == 0
    assert metrics == original  # history is projected, not rewritten
    card = public_result({"check_id": "cache", "status": "pass", "metrics": metrics})["display"]
    assert card["value"] == 0 and card["unit"] == "%"
    assert card["status"] == "pass"
    assert "180416" not in card["detail"]
    assert "不是缓存命中率" in card["detail"]


def test_openai_caching_does_not_double_count_cached_alias():
    result = cache_accounting(openai_metrics())
    assert result["injection_percent"] == 0
    assert result["comparable_input_tokens"] == 11955
    assert result["reported_read_tokens"] == 7808
    assert result["reported_write_tokens"] is None
    usage = Usage(prompt_tokens=100, cached_tokens=80, cache_read_tokens=80)
    assert reported_input(usage, Protocol.OPENAI_CHAT) == (100, "prompt_tokens_total")


def test_reported_input_requires_explicit_anthropic_cache_counters():
    usage = Usage(prompt_tokens=4, cache_read_tokens=100, cache_creation_tokens=20)
    assert reported_input(usage, Protocol.ANTHROPIC_MESSAGES) == (124, "input_plus_explicit_cache")
    usage.cache_creation_tokens = None
    assert reported_input(usage, Protocol.ANTHROPIC_MESSAGES)[0] is None


def test_normal_zero_cache_reads_are_measured_not_missing():
    metrics = openai_metrics()
    for row in metrics["rounds"]:
        row["cache_read_tokens"] = 0
    result = cache_accounting(metrics)
    assert result["injection_percent"] == 0
    assert result["reported_read_tokens"] == 0
    assert result["hit_rounds"] == 0


def test_excess_reads_are_positive_and_anomalous_not_a_hit_ratio():
    metrics = openai_metrics()
    metrics["rounds"][0]["retained_assistant_upper_tokens"] = 0
    metrics["rounds"][1]["cache_read_tokens"] = 4500
    result = cache_accounting(metrics)
    assert result["abnormal_read_tokens"] == 535  # 4500 minus preceding full input
    assert result["injection_percent"] == pytest.approx(535 / 11955 * 100)
    card = public_result({"check_id": "cache", "status": "pass", "metrics": metrics})["display"]
    assert card["value"] > 0
    assert card["status"] == "fail"


@pytest.mark.parametrize("field,value", [
    ("cache_read_tokens", None), ("cache_read_tokens", -1),
    ("cache_read_tokens", True), ("prompt_tokens", None),
    ("prompt_tokens", 0), ("prompt_tokens", float("nan")),
    ("cache_creation_tokens", None), ("ok", False), ("attempted", False),
])
def test_incomplete_or_invalid_rounds_do_not_turn_into_zero(field, value):
    metrics = run154_metrics()
    metrics["rounds"][2][field] = value
    # An uncached zero is legitimate for Anthropic; zero total is not.
    if field == "prompt_tokens" and value == 0:
        metrics["rounds"][2].update(cache_read_tokens=0, cache_creation_tokens=0)
    result = cache_accounting(metrics)
    assert result["injection_percent"] is None
    assert not result["complete"]
    card = public_result({"check_id": "cache", "status": "pass", "metrics": metrics})["display"]
    assert card["value"] is None
    assert card["status"] == "inconclusive"


def test_first_round_public_prefix_is_not_a_fake_hit():
    metrics = openai_metrics()
    metrics["rounds"][0].update(cache_read_tokens=20, cold_prefix_upper_tokens=64)
    assert cache_accounting(metrics)["injection_percent"] == 0
    metrics["rounds"][0]["cache_read_tokens"] = 1200
    assert cache_accounting(metrics)["abnormal_read_tokens"] == 1136


def test_first_round_retry_and_legacy_positive_read_lack_a_cold_baseline():
    metrics = openai_metrics()
    metrics["rounds"][0].update(cache_read_tokens=1200, cold_prefix_upper_tokens=64, attempts=2)
    result = cache_accounting(metrics)
    assert result["injection_percent"] is None
    assert result["rounds"][0]["reason"] == "retry_or_prior_request_uncertain"
    metrics["rounds"][0].pop("attempts")
    metrics["rounds"][0].pop("cold_prefix_upper_tokens")
    assert cache_accounting(metrics)["injection_percent"] is None


def test_missing_round_and_protocol_leave_rate_unknown():
    metrics = run154_metrics()
    metrics["rounds"].pop()
    assert cache_accounting(metrics)["injection_percent"] is None
    metrics = run154_metrics()
    metrics.pop("protocol")
    assert cache_accounting(metrics)["injection_percent"] is None
    assert cache_accounting({})["injection_percent"] is None


def test_writes_are_not_summed_into_reusable_prefix_bounds():
    metrics = run154_metrics()
    result = cache_accounting(metrics)
    for sample, previous in zip(result["rounds"][1:], result["rounds"]):
        assert sample["reusable_upper_tokens"] == previous["full_input_tokens"]


@pytest.mark.parametrize("turns", [[1, 1, 1], [0, 2, 3], [1, 3, 4], [2, 1, 3]])
def test_invalid_round_sequence_cannot_report_complete_zero(turns):
    metrics = openai_metrics()
    for row, turn in zip(metrics["rounds"], turns):
        row.update(round=turn, cache_read_tokens=0)
    assert cache_accounting(metrics)["injection_percent"] is None


@pytest.mark.parametrize("count", [0, -1, True, "3", None])
def test_invalid_explicit_round_count_is_not_silently_repaired(count):
    metrics = openai_metrics()
    metrics["round_count"] = count
    assert cache_accounting(metrics)["injection_percent"] is None


def test_tiny_excess_is_never_displayed_as_normal_zero():
    metrics = {"protocol": "openai_chat", "round_count": 2, "rounds": [
        {"round": 1, "ok": True, "prompt_tokens": 1000000, "cache_read_tokens": 0,
         "retained_assistant_upper_tokens": 0},
        {"round": 2, "ok": True, "prompt_tokens": 1000000, "cache_read_tokens": 1000001},
    ]}
    accounting = cache_accounting(metrics)
    assert accounting["abnormal_read_tokens"] == 1
    assert 0 < accounting["injection_percent"] < .01
    result = public_result({"check_id": "cache", "status": "pass", "metrics": metrics})
    assert result["status"] == "fail"
    assert result["display"]["value"] == "<0.01"


def test_retained_assistant_output_is_part_of_reusable_bound():
    metrics = openai_metrics()
    metrics["rounds"][0]["retained_assistant_upper_tokens"] = 15
    metrics["rounds"][1]["cache_read_tokens"] = 3980
    assert cache_accounting(metrics)["injection_percent"] == 0
    metrics["rounds"][1]["cache_read_tokens"] = 3981
    assert cache_accounting(metrics)["abnormal_read_tokens"] == 1
    metrics["rounds"][0].pop("retained_assistant_upper_tokens")
    assert cache_accounting(metrics)["injection_percent"] is None


@pytest.mark.parametrize("first_read,attempts,expected_status,expected_rate", [
    (20, 1, "pass", 0),
    (1900, 2, "inconclusive", None),
    (1900, 1, "fail", "positive"),
])
def test_live_check_and_projection_share_accounting(first_read, attempts, expected_status, expected_rate):
    import asyncio
    from aichecker.checks.base import Budget, CheckContext
    from aichecker.checks.cache import CacheCheck
    from aichecker.config import Config
    from aichecker.models import ProbeResponse, TargetSpec

    class Client:
        async def chat(self, request, recorder=None):
            turn = request.tags["round"]
            return ProbeResponse(ok=True, text=f"noted-{turn}",
                                 attempts=attempts if turn == 1 else 1,
                                 proxy_fallback=attempts > 1 and turn == 1,
                                 usage=Usage(prompt_tokens=2000 + turn * 20,
                                             cached_tokens=first_read if turn == 1 else 1900))

    ctx = CheckContext(TargetSpec(model="gpt-4o-mini"), Client(),
                       Config({"engine": {"retries": 0}}), store=None,
                       budget=Budget(20, 200000))
    result = asyncio.run(CacheCheck().run(ctx))
    assert result.status.value == expected_status
    rate = result.metrics["cache_accounting"]["injection_percent"]
    if expected_rate == "positive":
        assert rate > 0
    else:
        assert rate == expected_rate
    assert public_result(result)["display"]["value"] == (round(rate, 2) if rate is not None else None)


def fluctuating_input_metrics():
    """Run 2 counters only: no credentials, payloads, or provider response text."""
    return {
        "protocol": "openai_chat", "round_count": 6,
        "rounds": [
            {"round": turn, "attempted": True, "ok": True, "attempts": 1,
             "prompt_tokens": full, "cache_read_tokens": 8097 if turn == 6 else None,
             "cache_creation_tokens": None, "cold_prefix_upper_tokens": 64,
             "retained_assistant_upper_tokens": 15}
            for turn, full in enumerate([7129, 7180, 11570, 7283, 7334, 11816], 1)
        ],
    }


def test_later_hit_can_reuse_an_older_larger_prefix_without_fabricating_missing_reads():
    metrics = fluctuating_input_metrics()
    original = deepcopy(metrics)
    accounting = cache_accounting(metrics)

    assert accounting["version"] == 3
    assert accounting["valid_rounds"] == 1
    assert accounting["injection_percent"] is None
    assert accounting["abnormal_read_tokens"] == 0
    assert accounting["rounds"][-1]["reusable_upper_tokens"] == 11585
    assert accounting["rounds"][-1]["reusable_source_round"] == 3
    assert [row["reason"] for row in accounting["rounds"][:5]] == ["cache_read_missing"] * 5
    assert metrics == original


def test_explicit_zero_reads_make_the_same_prefix_history_fully_comparable():
    metrics = fluctuating_input_metrics()
    for row in metrics["rounds"][:5]:
        row["cache_read_tokens"] = 0
    accounting = cache_accounting(metrics)

    assert accounting["complete"]
    assert accounting["valid_rounds"] == 6
    assert accounting["injection_percent"] == 0
    assert accounting["reported_read_tokens"] == 8097


@pytest.mark.parametrize("last_input,last_read,expected_excess", [
    (11816, 11600, 15),  # Exceeds every previously sent prefix, including its retained output.
    (7000, 8097, 1097),  # An older larger input cannot justify more than the current full input.
])
def test_historical_prefix_bound_still_detects_real_excess(last_input, last_read, expected_excess):
    metrics = fluctuating_input_metrics()
    metrics["rounds"][-1].update(prompt_tokens=last_input, cache_read_tokens=last_read)
    accounting = cache_accounting(metrics)

    assert accounting["abnormal_read_tokens"] == expected_excess
    assert accounting["valid_rounds"] == 1
    assert accounting["injection_percent"] is None


def test_unknown_retained_output_on_the_largest_prefix_is_not_treated_as_zero():
    metrics = fluctuating_input_metrics()
    metrics["rounds"][2].pop("retained_assistant_upper_tokens")
    metrics["rounds"][-1]["cache_read_tokens"] = 11580
    accounting = cache_accounting(metrics)

    assert accounting["injection_percent"] is None
    assert accounting["rounds"][-1]["reason"] == "retained_assistant_bound_missing"
    assert accounting["rounds"][-1]["abnormal_read_tokens"] is None


def test_zero_prior_input_and_invalid_sequence_do_not_establish_a_prefix_bound():
    metrics = openai_metrics()
    metrics["rounds"][0]["prompt_tokens"] = 0
    assert cache_accounting(metrics)["rounds"][1]["reason"] == "reusable_prefix_bound_missing"
    metrics = fluctuating_input_metrics()
    metrics["rounds"][2]["round"] = 2
    accounting = cache_accounting(metrics)
    assert accounting["injection_percent"] is None
    assert accounting["rounds"][-1]["reason"] == "round_sequence_invalid"
    assert accounting["abnormal_read_tokens"] is None


@pytest.mark.parametrize("last_read,expected_status,expected_excess", [
    (8097, "inconclusive", 0),
    (11600, "fail", 15),
])
def test_live_fluctuating_counts_distinguish_missing_evidence_from_real_excess(
        last_read, expected_status, expected_excess):
    import asyncio
    from aichecker.checks.base import Budget, CheckContext
    from aichecker.checks.cache import CacheCheck
    from aichecker.config import Config
    from aichecker.models import ProbeResponse, TargetSpec

    class Client:
        async def chat(self, request, recorder=None):
            turn = request.tags["round"]
            return ProbeResponse(
                ok=True, text=f"noted-{turn}",
                usage=Usage(prompt_tokens=[7129, 7180, 11570, 7283, 7334, 11816][turn - 1],
                            cached_tokens=last_read if turn == 6 else None))

    ctx = CheckContext(TargetSpec(model="deepseek-v4.1-flash-1017"), Client(),
                       Config({"engine": {"retries": 0}}), store=None,
                       budget=Budget(20, 200000))
    result = asyncio.run(CacheCheck().run(ctx))

    assert result.status.value == expected_status
    assert result.metrics["cache_accounting"]["abnormal_read_tokens"] == expected_excess
    assert result.metrics["cache_accounting"]["injection_percent"] is None
    assert bool(result.findings) == bool(expected_excess)
    if expected_excess:
        assert "15 个超额缓存读取 token" in result.summary
        assert "整体缓存注入率" in result.summary
    else:
        assert "证据不足" in result.summary


@pytest.mark.parametrize("unknown", ["missing_input", "failed_request", "retry"])
@pytest.mark.parametrize("read,expected_excess,expected_reason", [
    (90, 0, None),
    (150, None, "prior_input_bound_missing"),
    (201, 1, None),
])
def test_uncertain_earlier_input_cannot_be_erased_by_a_later_success(
        unknown, read, expected_excess, expected_reason):
    rows = [
        {"round": turn, "attempted": True, "ok": True, "attempts": 1,
         "prompt_tokens": full, "cache_read_tokens": read if turn == 4 else 0,
         "retained_assistant_upper_tokens": 0}
        for turn, full in enumerate([100, 110, 120, 200], 1)
    ]
    if unknown == "missing_input":
        rows[1]["prompt_tokens"] = None
    elif unknown == "failed_request":
        rows[1].update(ok=False, prompt_tokens=None, cache_read_tokens=None)
    else:
        rows[1]["attempts"] = 2
    accounting = cache_accounting({"protocol": "openai_chat", "round_count": 4, "rounds": rows})

    last = accounting["rounds"][-1]
    assert last["abnormal_read_tokens"] == expected_excess
    assert last["reason"] == expected_reason
    if expected_reason:
        assert accounting["injection_percent"] is None
        assert accounting["abnormal_read_tokens"] == 0


def test_retry_does_not_hide_reads_exceeding_the_current_full_input():
    metrics = {"protocol": "openai_chat", "round_count": 1, "rounds": [
        {"round": 1, "ok": True, "attempts": 2, "prompt_tokens": 100,
         "cache_read_tokens": 101, "cold_prefix_upper_tokens": 64},
    ]}
    accounting = cache_accounting(metrics)
    assert accounting["abnormal_read_tokens"] == 1
    assert accounting["injection_percent"] == 1


@pytest.mark.parametrize("protocol", [Protocol.OPENAI_CHAT, Protocol.ANTHROPIC_MESSAGES])
def test_live_zero_full_inputs_do_not_prove_a_post_write_continuity_warning(protocol):
    import asyncio
    from aichecker.checks.base import Budget, CheckContext
    from aichecker.checks.cache import CacheCheck
    from aichecker.config import Config
    from aichecker.models import ProbeResponse, TargetSpec

    class Client:
        async def chat(self, request, recorder=None):
            first = request.tags["round"] == 1
            return ProbeResponse(ok=True, text="noted", usage=Usage(
                prompt_tokens=2000 if first else 0, cache_read_tokens=0,
                cache_creation_tokens=1000 if first else 0))

    context = CheckContext(TargetSpec(model="test", protocol=protocol), Client(),
                           Config({"engine": {"retries": 0}}), store=None,
                           budget=Budget(20, 200000))
    result = asyncio.run(CacheCheck().run(context))
    assert result.status.value == "inconclusive"
    assert result.metrics["cache_accounting"]["valid_rounds"] == 1
    assert not result.findings
    assert public_result(result)["status"] == "inconclusive"
