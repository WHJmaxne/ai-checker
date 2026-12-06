"""Numeric reports must interpret pre-upgrade records without inventing results."""
import pytest

from aichecker.engine.reporting import public_result, public_run


def test_legacy_fingerprint_failed_answers_are_not_missing():
    report = public_result({"check_id": "fingerprint", "status": "warn", "metrics": {
        "probe_results": [
            {"category": "self_identity", "passed": True, "ok": True},
            {"category": "capability", "passed": True, "ok": True},
            {"category": "instruction", "passed": False, "ok": True},
            {"category": "language", "passed": False, "ok": False},
        ]}})
    assert report["display"]["value"] == 50
    rows = {row["label"]: row["value"] for row in report["display"]["rows"]}
    assert rows["可用未通过"] == 1
    assert rows["缺失/未完成"] == 1


def test_legacy_iq_uses_aggregate_counts_not_truncated_failures():
    report = public_result({"check_id": "iq", "status": "fail", "metrics": {
        "items_total": 138,
        "by_difficulty": {"t1": {"n": 33, "passed": 24},
                          "t2": {"n": 59, "passed": 18},
                          "t3": {"n": 46, "passed": 4}},
        "failed_items": [{}] * 40,
    }})
    assert report["display"]["value"] == pytest.approx(33.3)
    assert "46/138" in report["display"]["detail"]


def test_legacy_two_point_token_estimate_is_explicitly_approximate():
    report = public_result({"check_id": "injection", "status": "warn", "metrics": {
        "prompt_offset": {"usable": False, "exact_local_counting": False, "cases": [
            {"ok": True, "local_tokens": 10, "reported_prompt_tokens": 400},
            {"ok": True, "local_tokens": 1000, "reported_prompt_tokens": 2380},
        ]}}})
    display = report["display"]
    assert display["value"] == 380
    assert display["estimated"] is True
    assert "旧报告两档" in display["detail"]


def test_negative_net_offset_is_not_negative_injection():
    report = public_result({"check_id": "injection", "status": "pass", "metrics": {
        "prompt_offset": {"usable": True, "constant_overhead_tokens": -20,
                          "incremental_inflation_pct": 0}}})
    assert report["display"]["value"] == 0
    assert "净低报" in report["display"]["detail"]
    assert report["display"]["rows"][0]["value"] == -20


def test_sync_metadata_is_not_a_missing_check():
    report = public_run({"id": 1, "suite": ["panel_sync", "iq"], "status": "done",
                         "summary": {"overall_status": "pass"}},
                        [{"check_id": "iq", "status": "pass", "metrics": {"passed": 4}}])
    assert report["summary"]["coverage"]["requested"] == 1
    assert report["summary"]["coverage"]["missing"] == 0
    assert report["summary"]["overall_status"] == "pass"
