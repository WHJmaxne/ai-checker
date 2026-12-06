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
