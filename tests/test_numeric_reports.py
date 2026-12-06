from __future__ import annotations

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
