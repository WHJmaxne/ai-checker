"""Conservative coverage and evidence-safe report projections."""
import pytest

from aichecker.engine.reporting import public_report, public_run


@pytest.mark.parametrize("text", [
    "refresh_token=private-value", "token=private-value", "token: private-value",
    'refresh_token="private-value"', "https://example.com?token=private-value&x=1",
])
def test_text_credentials_are_redacted(text):
    report = public_report({"evidence": text})
    assert "private-value" not in report["evidence"]
    assert "redacted" in report["evidence"]


def test_missing_historical_suite_cannot_imply_complete_coverage():
    run = {"id": 1, "status": "done", "summary": {"overall_status": "pass"}}
    result = {"check_id": "iq", "status": "pass", "summary": "已完成"}
    summary = public_run(run, [result])["summary"]
    assert summary["overall_status"] != "pass"
    assert summary["coverage"]["known"] is False
    assert summary["coverage"]["requested"] is None
    assert "检测范围未知" in summary["conclusion"]


def test_partial_evidence_overrides_legacy_pass():
    run = {"id": 1, "status": "done", "suite": ["fingerprint"],
           "summary": {"overall_status": "pass", "conclusion": "通过"}}
    summary = public_run(run, [{"check_id": "fingerprint", "status": "inconclusive"}])["summary"]
    assert summary["overall_status"] == "inconclusive"
    assert summary["conclusion"] != "通过"


def test_grading_spec_is_evidence_not_a_user_score():
    raw = {"score": 90, "metrics": {"items": [{"grade": {"type": "numeric_eq", "value": 42},
                                                "response": "42"}]}}
    result = public_report(raw)
    assert "score" not in result
    assert result["metrics"]["items"][0]["grade"]["value"] == 42
