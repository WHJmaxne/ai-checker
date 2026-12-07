from aichecker.engine.chanshui import _normalized_coefficients
from aichecker.engine.chanshui_scoring import section_points


def test_total_coefficients_use_largest_remainder_and_stable_source_order():
    assert _normalized_coefficients({"a": 1, "b": 1, "c": 1}) == {
        "a": 34, "b": 33, "c": 33,
    }


def test_numeric_fingerprint_only_costs_points_for_a_confirmed_mismatch():
    requested = "deepseek-v4.1-flash-1017"
    raw = {"metrics": {
        "numeric_attribution": True, "family": "gpt", "top_model": "gpt-4o",
        "top_prob": 0.9995, "used_outputs": 5, "low_confidence": False,
    }}
    assert section_points("fingerprint", raw, "warn", requested) == (0, 10, True, True)

    raw["metrics"].update({"family": "deepseek", "top_model": "deepseek-v4.1-flash-1017",
                           "top_prob": 0.9995})
    assert section_points("fingerprint", raw, "pass", requested) == (10, 10, True, True)

    raw["metrics"].update({"family": "gpt", "top_model": "gpt-4o", "top_prob": 0.9})
    assert section_points("fingerprint", raw, "warn", requested) == (10, 10, True, True)


def test_source_style_points_preserve_injection_max_and_unsupported_web_applicability():
    injection = {"metrics": {"reference_injection": {
        "reliable": True, "score": 8, "max_score": 10,
    }}}
    assert section_points("injection", injection, "pass", "model") == (8, 10, True, True)

    unsupported_web = {"metrics": {
        "availability": "unknown_no_standardized_browsing_interface",
    }}
    assert section_points("web", unsupported_web, "inconclusive", "model") == (0, 0, False, False)


def test_provider_scores_count_only_hard_observed_checks():
    deepseek = {"metrics": {"checks": {
        "format_ok": {"verdict": "official"},
        "format_bad": {"verdict": "suspicious"},
        "soft_probe": {"verdict": "official", "soft": True},
        "missing": {"verdict": "unknown"},
    }}}
    assert section_points("deepseek_official", deepseek, "warn", "deepseek-chat") == (
        1, 2, True, True)


def test_pelican_and_retired_billing_probes_do_not_affect_stream_integrity():
    from aichecker.engine.chanshui import _integrity_report

    non_integrity_probes = [
        {"purpose": "pelican:generate", "ok": True, "stream_complete": True,
         "payload": {"stream": True}},
        {"purpose": "billing:legacy", "ok": True, "stream_complete": True,
         "payload": {"stream": True}},
    ]
    empty = _integrity_report({}, "test-model", "openai_chat", set(), [])
    pelican_only = _integrity_report({}, "test-model", "openai_chat", {"pelican"},
                                    non_integrity_probes)
    assert pelican_only == empty
    assert pelican_only["score"] is None
    standard = {"purpose": "token_audit:stream", "ok": True,
                "stream_complete": False, "payload": {"stream": True}}
    baseline = _integrity_report({}, "test-model", "openai_chat", {"token_audit"}, [standard])
    mixed = _integrity_report({}, "test-model", "openai_chat", {"token_audit", "pelican"},
                              [*non_integrity_probes, standard])
    assert mixed == baseline
    assert mixed["score"] == 0


def test_pelican_legacy_section_has_no_score_and_keeps_total_unchanged():
    from aichecker.engine.chanshui import chanshui_report

    tools = {"check_id": "tools", "status": "pass", "metrics": {"tool_verdict": "pass"}}
    pelican = {"check_id": "pelican", "status": "pass", "score": 100,
               "metrics": {"generated": True, "structure": {"complete": True},
                           "manual_visual_review": True}}
    baseline = chanshui_report({"suite": ["tools"], "status": "done"}, [tools])
    mixed = chanshui_report({"suite": ["tools", "pelican"], "status": "done"}, [tools, pelican],
                           [{"purpose": "pelican:generate", "ok": True, "stream_complete": True}])
    assert mixed["verdict"]["total"] == baseline["verdict"]["total"]
    assert mixed["verdict"]["integrity"] == baseline["verdict"]["integrity"]
    assert "score" not in mixed["verdict"]["pelican"]
    assert "score" not in mixed["verdict"]["sections"]["pelican"]
    assert mixed["verdict"]["pelican"]["display"]["value"] is None
