from __future__ import annotations

from copy import deepcopy

import pytest

from aichecker.engine.reporting import public_result, public_run


def test_fingerprint_display_is_behavior_match_rate_not_model_probability():
    result = public_result({
        "check_id": "fingerprint", "title": "模型行为指纹", "status": "warn",
        "summary": "部分指纹", "metrics": {
            "probes_requested": 4,
            "probe_results": [
                {"category": "instruction", "available": True, "passed": True},
                {"category": "capability", "available": True, "passed": False},
                {"category": "self_identity", "available": True, "passed": False},
                {"category": "instruction", "available": False, "passed": False},
            ],
        },
    })
    display = result["display"]
    assert display["title"] == "行为指纹匹配率"
    assert display["value"] == 50.0
    assert display["unit"] == "%"
    assert "有效样本" in display["detail"]
    assert "身份自述仅作线索" in display["detail"]
    assert [row["value"] for row in display["rows"][:3]] == [1, 1, 1]


def test_iq_score_excludes_unscored_items_and_uses_out_of_100_unit():
    result = public_result({
        "check_id": "iq", "title": "确定性能力验证", "status": "warn",
        "summary": "能力未全测", "metrics": {
            "items_total": 4,
            "items": [
                {"state": "passed"}, {"state": "failed"},
                {"state": "missing"}, {"state": "missing"},
            ],
        },
    })
    display = result["display"]
    assert display["title"] == "能力得分"
    assert display["label"] == "能力得分"
    assert display["value"] == 50.0
    assert display["unit"] == "/100"
    assert "完成/计划 2/4" in display["detail"]
    assert "不计作答错" in display["detail"]


def test_iq_without_any_scorable_answer_is_null_not_zero():
    result = public_result({
        "check_id": "iq", "status": "inconclusive", "metrics": {
            "items_total": 3, "completed_items": [],
            "failed_items": [], "missing_items": [{"state": "missing"}],
        },
    })
    assert result["display"]["value"] is None
    assert "0/3" in result["display"]["detail"]


def test_iq_does_not_present_a_score_when_most_answers_never_arrived():
    """A relay returning 8 empty answers is not "a model that scored 0"."""
    result = public_result({
        "check_id": "iq", "status": "inconclusive",
        "summary": "IQ 任务完成 0/9，缺项 8，输出截断 8",
        "metrics": {
            "items_total": 9, "score": 0, "max_score": 100, "truncated": 8,
            "items": [{"state": "failed"}] + [{"state": "missing"}] * 8,
        },
    })
    display = result["display"]
    assert display["value"] is None
    assert display["unit"] == ""
    assert "不计分" in display["label"]
    assert "截断" in display["detail"]


def test_iq_keeps_the_score_when_at_least_half_the_paper_was_answered():
    result = public_result({
        "check_id": "iq", "status": "warn",
        "metrics": {
            "items_total": 4, "score": 50, "max_score": 100,
            "items": [{"state": "passed"}, {"state": "failed"},
                      {"state": "missing"}, {"state": "missing"}],
        },
    })
    display = result["display"]
    assert display["value"] == 50.0
    assert display["unit"] == "/100"
    assert display["label"] == "能力得分"


def test_injection_requires_three_valid_lengths_and_reports_fixed_and_scaled_parts():
    result = public_result({
        "check_id": "injection", "status": "warn", "metrics": {
            "confirmed": ["direct_override"],
            "probes": [{"probe_id": "direct_override", "verdict": "confirmed"}],
            "prompt_offset": {
                "usable": True, "constant_overhead_tokens": 380.0,
                "input_slope": 1.5, "incremental_inflation_pct": 50.0,
                "sample_count": 3, "estimated": False,
            },
        },
    })
    display = result["display"]
    assert display["title"] == "注入量估算"
    assert display["label"] == "估算注入量"
    assert display["value"] == 380.0
    assert display["unit"] == "token"
    assert display["estimated"] is True
    assert any(row["label"] == "剔除固定偏移后的输入膨胀" and row["value"] == 50.0
               for row in display["rows"])

    historical = public_result({
        "check_id": "injection", "status": "warn", "metrics": {
            "prompt_offset": {"usable": False, "base_offset": 380,
                              "offset_spread": 100, "cases": [{}, {}]},
        },
    })["display"]
    assert historical["value"] is None
    assert historical["rows"][0]["value"] is None
    assert "未测" in historical["detail"]


def test_token_audit_display_exposes_input_and_output_inflation():
    result = public_result({
        "check_id": "token_audit", "status": "fail", "metrics": {
            "prompt_tokens": {"local_total": 400, "reported_total": 500,
                              "usable_samples": 2, "inflation_percent": 25.0,
                              "estimated": False},
            "completion_tokens": {"local": 12, "reported": 18, "ratio": 1.5,
                                  "inflation_percent": 50.0, "estimated": False},
        },
    })
    display = result["display"]
    assert display["value"] == 25.0
    assert display["unit"] == "%"
    assert any(row["label"] == "输出膨胀" and row["value"] == 50.0
               for row in display["rows"])


def test_public_run_summary_cards_reuse_display_and_add_check_id():
    report = public_run(
        {"id": 5, "status": "done", "suite": ["iq"]},
        [{"check_id": "iq", "title": "能力", "status": "pass",
          "metrics": {"items_total": 2, "items": [
              {"state": "passed"}, {"state": "passed"}]}}],
    )
    card = report["summary"]["cards"][0]
    check = report["summary"]["checks"][0]
    assert card["check_id"] == "iq"
    assert card["value"] == 100.0 and card["unit"] == "/100"
    assert {key: card[key] for key in check["display"]} == check["display"]


def test_other_check_without_numeric_projection_has_explicit_status_label():
    result = public_result({"check_id": "misc", "title": "其他检测",
                            "status": "pass", "summary": "检查通过。", "metrics": {}})
    assert result["display"]["value"] is None
    assert result["display"]["unit"] == ""
    assert result["display"]["label"] == "状态：检查通过"


def test_injection_byte_slope_is_not_displayed_as_inflation_percent():
    result = public_result({
        "check_id": "injection", "status": "pass", "metrics": {
            "prompt_offset": {
                "usable": True, "constant_overhead_tokens": 31.0,
                "input_slope": 0.5, "slope_unit": "token/byte",
                "incremental_inflation_pct": None, "estimated": True,
                "sample_count": 3,
            },
        },
    })
    display = result["display"]
    assert display["value"] == 31.0
    assert "0.500 token/字节" in display["detail"]
    slope = next(row for row in display["rows"] if row["label"] == "输入 usage 斜率")
    assert slope["value"] == 0.5 and slope["unit"] == "token/字节"
    assert not any(row["label"] == "剔除固定偏移后的输入膨胀"
                   for row in display["rows"])


def test_warn_reports_show_measured_results_without_review_prompts():
    from aichecker.engine.reporting import public_result

    result = public_result({
        "check_id": "token_audit", "title": "Token 检测", "status": "warn",
        "summary": "检查发现需要关注的情况。", "metrics": {
            "prompt_tokens": {"local_total": 100, "reported_total": 75,
                              "usable_samples": 1, "inflation_percent": -25.0,
                              "estimated": True},
            "completion_tokens": {"local": 20, "reported": 15,
                                  "inflation_percent": -25.0, "estimated": True},
        },
        "findings": [{"title": "流式正文不一致", "detail": "流式 0 字符，非流式 20 字符。"}],
    })
    serialized = __import__("json").dumps({
        "summary": result["summary"], "conclusion": result["conclusion"],
        "display": result["display"], "findings": result["findings"],
    }, ensure_ascii=False)

    assert result["status"] == "warn"
    assert result["display"]["value"] == -25.0
    assert "流式正文不一致" in result["summary"]
    assert "需复核" not in serialized and "需要关注" not in serialized

    report = public_run({
        "id": 41, "status": "done", "suite": ["token_audit"],
        "summary": {"overall_status": "warn", "conclusion": "检测已完成，存在需要关注的项目。"},
    }, [result])
    summary = report["summary"]
    assert summary["overall_status"] == "warn"
    assert "需复核" not in summary["conclusion"]
    assert "需要关注" not in summary["conclusion"]
    assert summary["cards"][0]["value"] == -25.0


def _historical_cache(last_read=8097):
    """Counter-only replay; the old aggregate deliberately contradicts v3."""
    return {
        "check_id": "cache", "status": "fail", "summary": "旧缓存异常 748 token",
        "metrics": {
            "protocol": "openai_chat", "round_count": 6,
            "continuity": "inconsistent", "issue": "read_exceeds_reusable_prefix",
            "cache_accounting": {"version": 2, "abnormal_read_tokens": 748},
            "rounds": [
                {"round": turn, "ok": True, "attempted": True, "attempts": 1,
                 "prompt_tokens": prompt, "retained_assistant_upper_tokens": 15,
                 "cache_read_tokens": last_read if turn == 6 else None,
                 "cache_creation_tokens": None, "cold_prefix_upper_tokens": 64}
                for turn, prompt in enumerate([7129, 7180, 11570, 7283, 7334, 11816], 1)
            ],
        },
    }


@pytest.mark.parametrize("stored_status", ["pass", "warn", "fail", "inconclusive"])
def test_historical_cache_recomputes_status_and_metrics_without_mutation(stored_status):
    raw = _historical_cache()
    raw["status"] = stored_status
    before = deepcopy(raw)
    result = public_result(raw)

    assert raw == before
    assert result["status"] == result["display"]["status"] == "inconclusive"
    assert result["display"]["value"] is None
    assert result["display"]["placeholder"] == "数据不足，无法计算注入率"
    assert "有效 1/6 轮" in result["summary"]
    assert "748" not in result["summary"]
    assert result["metrics"]["cache_accounting"]["abnormal_read_tokens"] == 0
    assert result["metrics"]["cache_accounting"]["injection_percent"] is None
    assert result["metrics"]["issue"] is None
    assert result["metrics"]["continuity"] == "partial"
    if stored_status != "inconclusive":
        assert result["stored_status"] == stored_status
    assert public_result(result) == result


def test_partial_cache_with_confirmed_local_excess_keeps_failure_and_unknown_rate():
    result = public_result(_historical_cache(last_read=12000))
    assert result["status"] == result["display"]["status"] == "fail"
    assert result["display"]["value"] is None
    assert result["display"]["placeholder"] == "整体注入率未知"
    accounting = result["metrics"]["cache_accounting"]
    assert accounting["abnormal_read_tokens"] == 415
    assert accounting["valid_rounds"] == 1 and accounting["complete"] is False
    assert "415" in result["summary"] and "有效 1/6 轮" in result["summary"]
    assert "整体缓存注入率未知" in result["summary"]
    assert "不证明实际扣费" in result["summary"]
    row = next(row for row in result["display"]["rows"] if row["label"] == "异常缓存读取")
    assert row["value"] == 415 and row["unit"] == "token"


def test_cache_without_any_read_evidence_never_keeps_a_legacy_failure_or_zero_rate():
    result = public_result(_historical_cache(last_read=None))
    assert result["status"] == "inconclusive"
    assert result["display"]["value"] is None
    assert result["display"]["placeholder"] == "缓存字段缺失"
    accounting = result["metrics"]["cache_accounting"]
    assert accounting["abnormal_read_tokens"] is None
    assert accounting["valid_rounds"] == 0
    assert "有效 0/6 轮" in result["summary"]


def test_complete_normal_cache_replaces_legacy_failure_with_measured_zero():
    raw = _historical_cache()
    for row in raw["metrics"]["rounds"]:
        row["cache_read_tokens"] = 0 if row["round"] == 1 else 7000
    result = public_result(raw)
    assert result["status"] == "pass"
    assert result["stored_status"] == "fail"
    assert result["display"]["value"] == 0
    assert result["metrics"]["continuity"] == "confirmed"


def test_complete_cache_keeps_explicit_post_write_zero_as_a_continuity_warning():
    raw = _historical_cache()
    for row in raw["metrics"]["rounds"]:
        row["cache_read_tokens"] = 0
    raw["metrics"]["rounds"][0]["cache_creation_tokens"] = 7000
    raw["findings"] = [{"check_id": "cache", "severity": "high",
                        "title": "旧超额读取结论", "detail": "旧数值异常"}]
    result = public_result(raw)
    assert result["status"] == "warn"
    assert result["display"]["value"] == 0
    assert result["metrics"]["continuity"] == "write_without_read"
    assert "连续性存在差异" in result["summary"]
    assert "旧超额读取结论" not in result["summary"]
    assert result["findings"][0]["severity"] == "medium"
    assert result["findings"][0]["stored_severity"] == "high"


def test_partial_cache_with_explicit_post_write_zero_keeps_live_and_historical_warning():
    import asyncio

    from aichecker.checks.base import Budget, CheckContext
    from aichecker.checks.cache import CacheCheck
    from aichecker.config import Config
    from aichecker.models import ProbeResponse, TargetSpec, Usage

    historical = _historical_cache(last_read=0)
    historical["status"] = "warn"
    historical["metrics"]["rounds"][0]["cache_creation_tokens"] = 7000

    class Client:
        async def chat(self, request, recorder=None):
            turn = request.tags["round"]
            row = historical["metrics"]["rounds"][turn - 1]
            return ProbeResponse(ok=True, text=f"noted-{turn}", usage=Usage(
                prompt_tokens=row["prompt_tokens"],
                cache_read_tokens=row["cache_read_tokens"],
                cache_creation_tokens=row["cache_creation_tokens"],
            ))

    context = CheckContext(TargetSpec(model="gpt-4o-mini"), Client(),
                           Config({"checks": {}}), store=None, budget=Budget(20, 200000))
    live = asyncio.run(CacheCheck().run(context))
    assert live.status.value == "warn"
    for result in (public_result(historical), public_result(live)):
        assert result["status"] == result["display"]["status"] == "warn"
        assert result["display"]["value"] is None
        assert result["metrics"]["cache_accounting"]["complete"] is False
        assert "有效 1/6 轮" in result["summary"]
        assert "明确读取为零" in result["summary"]
        assert "整体缓存注入率未知" in result["summary"]


@pytest.mark.parametrize("stored_status", ["error", "skipped"])
def test_cache_reprojection_preserves_execution_failure(stored_status):
    raw = _historical_cache()
    raw["status"] = stored_status
    assert public_result(raw)["status"] == stored_status


@pytest.mark.parametrize("other_status,expected", [
    ("pass", "inconclusive"), ("warn", "warn"), ("fail", "fail"),
])
def test_cache_reclassification_recomputes_only_affected_run_aggregate(other_status, expected):
    cache = _historical_cache()
    run = {"id": 90, "status": "done", "suite": ["cache", "misc"],
           "summary": {"overall_status": "fail", "conclusion": "旧缓存发现异常。"}}
    summary = public_run(run, [cache, {"check_id": "misc", "status": other_status}])["summary"]
    assert summary["overall_status"] == expected
    assert summary["checks"][0]["status"] == summary["cards"][0]["status"] == "inconclusive"
    assert summary["conclusion"] != "旧缓存发现异常。"
    assert summary["coverage"]["completed"] == 2


def test_partial_confirmed_cache_anomaly_keeps_failed_run_aggregate():
    run = {"id": 90, "status": "done", "suite": ["cache"],
           "summary": {"overall_status": "pass", "conclusion": "旧通过。"}}
    summary = public_run(run, [_historical_cache(last_read=12000)])["summary"]
    assert summary["overall_status"] == "fail"
    assert summary["cards"][0]["value"] is None
    assert summary["cards"][0]["status"] == "fail"


def test_other_legacy_aggregate_is_not_reinterpreted_without_cache_reclassification():
    run = {"id": 90, "status": "done", "suite": ["misc"],
           "summary": {"overall_status": "fail", "conclusion": "保留其他领域的历史结论。"}}
    summary = public_run(run, [{"check_id": "misc", "status": "inconclusive"}])["summary"]
    assert summary["overall_status"] == "fail"
    assert summary["conclusion"] == "保留其他领域的历史结论。"


@pytest.mark.parametrize("generated,complete,status,expected", [
    (True, True, "pass", "已生成"),
    (True, False, "inconclusive", "未完成"),
    (False, False, "error", "未完成"),
])
def test_pelican_display_reports_generation_and_structure_without_quality_scores(
    generated, complete, status, expected,
):
    result = public_result({
        "check_id": "pelican", "status": status, "score": 100, "confidence": 1,
        "metrics": {
            "generated": generated, "output_bytes": 240 if generated else 0,
            "finish_reason": "stop" if complete else "length", "stream_complete": complete,
            "requires_scripts": True, "manual_visual_review": True,
            "artifact": {"id": 5, "bytes": 240, "sha256": "abc", "available": generated},
            "structure": {"html": generated, "svg": generated, "no_code_fences": True,
                          "no_external_resources": True, "complete": complete},
        },
    })
    display = result["display"]
    assert display["title"] == "鹈鹕骑自行车"
    assert display["label"] == "生成与结构检查"
    assert display["value"] is None and display["unit"] == ""
    assert display["value_text"] == expected
    assert display["estimated"] is False
    assert "人工查看" in display["detail"] or "不形成视觉质量结论" in display["detail"]
    assert "隔离执行" in display["detail"]
    assert "score" not in result and "confidence" not in result
    assert not any(row.get("unit") in {"%", "/100", "分"} for row in display["rows"])
    assert result["metrics"]["artifact"]["id"] == 5
