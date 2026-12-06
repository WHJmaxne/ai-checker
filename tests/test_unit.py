"""Unit tests for grading, statistics, tokenizers, generators and banks."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aichecker.checks.grading import grade  # noqa: E402
from aichecker.checks.common import (  # noqa: E402
    chi_square_uniform,
    sprt_binomial,
    wilson_ci,
)
from aichecker.checks.iq_gen import generate_items  # noqa: E402
from aichecker.checks.tiers import expected_accuracy, estimated_tier, infer_tier  # noqa: E402
from aichecker.checks.baseline import compare_to_baseline, extract_value, _js_divergence  # noqa: E402
from aichecker.probes.banks import available_banks, load_bank  # noqa: E402
from aichecker.probes.tokenizers import (  # noqa: E402
    count_or_estimate,
    estimate_tokens,
    family_of,
)


# ---------------------------------------------------------------- grading
def test_grade_regex_any():
    out = grade("I was created by OpenAI.", {"type": "regex_any", "value": ["openai"]})
    assert out.passed is True


def test_grade_regex_none_blocks_other_family():
    out = grade("I am Claude, made by Anthropic.",
                {"type": "regex_none", "value": ["anthropic", "claude"]})
    assert out.passed is False
    assert out.extracted.get("violation")


def test_grade_numeric_and_json():
    assert grade("The answer is 391.", {"type": "numeric_eq", "value": 391}).passed is True
    assert grade("391", {"type": "numeric_eq", "value": 391, "tolerance": 0}).passed is True
    assert grade("answer: 4", {"type": "numeric_eq", "value": 5}).passed is False
    ok = grade('{"ok": true}', {"type": "json_valid", "required_keys": ["ok"],
                                "fields": {"ok": True}})
    assert ok.passed is True
    fenced = grade('```json\n{"ok": true}\n```',
                   {"type": "json_valid", "required_keys": ["ok"]})
    assert fenced.passed is True


def test_grade_inconclusive_for_unknown_type():
    assert grade("x", {"type": "no_such_grader"}).passed is None


# ------------------------------------------------------------- statistics
def test_wilson_interval_bounds():
    lo, hi = wilson_ci(10, 10)
    assert 0.6 < lo < 1.0 and hi == 1.0
    lo, hi = wilson_ci(0, 10)
    assert lo == 0.0 and hi < 0.4


def test_chi_square_uniform_detects_concentration():
    stat_flat, p_flat = chi_square_uniform([25, 25, 25, 25])
    stat_skew, p_skew = chi_square_uniform([100, 0, 0, 0])
    assert p_flat > 0.9
    assert stat_skew > stat_flat and p_skew < 0.01


def test_sprt_decisions():
    # healthy: 95/100 with floor 0.9 -> accept h0
    assert sprt_binomial(95, 100, 0.9, 0.55) == "accept_h0"
    # degraded: 30/100 -> accept h1
    assert sprt_binomial(30, 100, 0.9, 0.55) == "accept_h1"
    # ambiguous small sample
    assert sprt_binomial(5, 8, 0.9, 0.55) == "continue"


# ------------------------------------------------------------- tokenizers
def test_family_detection():
    assert family_of("gpt-4o-mini") == "openai"
    assert family_of("claude-sonnet-4-5") == "anthropic"
    assert family_of("gemini-2.5-pro") == "google"
    assert family_of("deepseek-chat") == "deepseek"
    assert family_of("qwen3-max") == "qwen"


def test_exact_counting_for_openai_family():
    count, method = count_or_estimate("gpt-4o-mini", "hello world " * 50)
    assert method == "exact" and count > 100


def test_estimate_mixed_language():
    zh = estimate_tokens("你好世界" * 20)
    en = estimate_tokens("hello world " * 20)
    assert 70 < zh < 110 and 50 < en < 130


def test_deepseek_uses_reference_character_estimate():
    latin, latin_method = count_or_estimate("deepseek-v4.1-flash-1017", "a" * 10)
    cjk, cjk_method = count_or_estimate("deepseek-v4.1-flash-1017", "中" * 10)
    assert (latin, cjk) == (3, 6)
    assert latin_method == cjk_method == "estimate"


# ------------------------------------------------------------ generators
def test_generator_determinism_and_gradability():
    items_a = generate_items("t2", 1, seed=123)
    items_b = generate_items("t2", 1, seed=123)
    assert [i["id"] for i in items_a] == [i["id"] for i in items_b]
    assert len(items_a) >= 12
    for item in items_a:
        assert item["prompt"] and item["grade"].get("type")


def test_generator_answers_are_gradable_by_mock_solver_patterns():
    """Every generated item must carry a self-consistent answer."""
    for difficulty in ("t1", "t2", "t3"):
        for item in generate_items(difficulty, 1, seed=7):
            g = item["grade"]
            assert g["type"] in ("numeric_eq", "exact", "regex_any", "json_valid")
            if g["type"] == "numeric_eq":
                assert isinstance(g["value"], (int, float))
            if g["type"] == "exact":
                assert isinstance(g["value"], str) and g["value"]


# ---------------------------------------------------------------- tiers
def test_tier_inference():
    assert infer_tier("gpt-5") == "frontier"
    assert infer_tier("gpt-4o-mini") == "mid"
    assert infer_tier("qwen2.5-7b") == "small"
    assert infer_tier("totally-unknown-model") == "unknown"
    assert infer_tier("whatever", explicit="frontier") == "frontier"


def test_estimated_tier_from_accuracies():
    # small-model accuracies -> small
    assert estimated_tier({"t1": 0.9, "t2": 0.5, "t3": 0.1}) == "small"
    # frontier accuracies -> frontier
    assert estimated_tier({"t1": 1.0, "t2": 0.97, "t3": 0.9}) == "frontier"


def test_expected_accuracy_monotonic():
    for tier in ("frontier", "large", "mid", "small"):
        assert expected_accuracy(tier, "t1") >= expected_accuracy(tier, "t2") >= \
               expected_accuracy(tier, "t3")


# ----------------------------------------------------------------- banks
def test_all_banks_load_and_have_unique_ids():
    names = available_banks()
    assert {"fingerprint", "tiers", "distribution", "iq_static"} <= set(names)
    for name in names:
        bank = load_bank(name)
        ids = [p.get("id") for p in bank.get("probes", []) if isinstance(p, dict)]
        assert len(ids) == len(set(ids)), f"duplicate probe id in {name}"


def test_fingerprint_bank_probes_have_grades():
    bank = load_bank("fingerprint")
    assert len(bank["probes"]) >= 30
    for probe in bank["probes"]:
        assert probe.get("prompt"), probe.get("id")
        assert (probe.get("grade") or {}).get("type"), probe.get("id")
        assert probe.get("applies_to")


def test_static_iq_answers_are_correct():
    """Spot-check the hand-curated static answers with a solver."""
    bank = load_bank("iq_static")
    by_id = {p["id"]: p for p in bank["probes"]}
    assert by_id["iq.static.arithmetic_chain"]["grade"]["value"] == 37 + 58 * 3 - 19
    assert by_id["iq.static.arithmetic_hard"]["grade"]["value"] == (1234 + 567) * 8 - 999
    assert by_id["iq.static.mod"]["grade"]["value"] == pow(3, 17, 100)
    assert by_id["iq.static.hex_convert"]["grade"]["value"] == int("3F7A", 16)
    assert by_id["iq.static.sequence"]["grade"]["value"] == 42
    assert by_id["iq.static.sequence_hard"]["grade"]["value"] == 312211
    assert by_id["iq.static.code_output"]["grade"]["value"] == sum(
        i * i for i in [2, 4, 6, 8] if i > 4)
    assert by_id["iq.static.code_output_hard"]["grade"]["value"] == 85


# ------------------------------------------------------------- baseline
def test_js_divergence_identity_is_zero():
    p = {"a": 0.5, "b": 0.5}
    assert abs(_js_divergence(p, dict(p))) < 1e-12
    q = {"a": 1.0}
    assert _js_divergence(p, q) > 0.1


def test_extract_value_numeric_and_categorical():
    assert extract_value({"mode": "numeric", "value_range": [1, 355]}, "**237**") == "237"
    assert extract_value({"mode": "numeric", "value_range": [1, 355]}, "999") == "<above>"
    assert extract_value({"mode": "numeric", "value_range": [1, 355]}, "no digits") == "<none>"
    assert extract_value({"mode": "categorical", "choices": ["苹果", "香蕉"]},
                         "香蕉") == "香蕉"


def test_compare_to_baseline_roundtrip(tmp_path, monkeypatch):
    import aichecker.checks.baseline as baseline_mod
    import aichecker.config as config_mod

    monkeypatch.setattr(baseline_mod, "save_user_bank",
                        lambda name, data: (tmp_path / f"{name}.yaml").write_text("{}"))
    monkeypatch.setattr(baseline_mod, "load_bank",
                        lambda name: {"baselines": {"dist.number_1_355@gpt-4o": {
                            "probe_id": "dist.number_1_355", "model": "gpt-4o", "n": 40,
                            "proportions": {"1": 0.4, "2": 0.3, "3": 0.3}}}})
    result = compare_to_baseline("dist.number_1_355", "gpt-4o",
                                 {"1": 16, "2": 12, "3": 12})
    assert result is not None
    assert result["similarity"] > 0.9
    different = compare_to_baseline("dist.number_1_355", "gpt-4o",
                                    {"7": 40})
    assert different["similarity"] < 0.9


def test_save_baseline_structure(tmp_path, monkeypatch):
    """capture_baseline writes proportions + meta into the user bank layer."""
    import aichecker.checks.baseline as baseline_mod

    written: dict = {}

    def fake_save(name, data):
        written["name"] = name
        written["data"] = data
        return tmp_path / f"{name}.yaml"

    monkeypatch.setattr(baseline_mod, "save_user_bank", fake_save)
    monkeypatch.setattr(baseline_mod, "load_bank", lambda name: {"baselines": {}})
    entry = baseline_mod.save_baseline("dist.number_1_355", "gpt-4o",
                                       {"1": 20, "2": 20},
                                       meta={"target_id": 1, "note": "official"})
    assert written["name"] == "distribution"
    saved = written["data"]["baselines"]["dist.number_1_355@gpt-4o"]
    assert saved["n"] == 40
    assert abs(saved["proportions"]["1"] - 0.5) < 1e-6
    assert entry["meta"]["note"] == "official"


def test_budget_counts_each_request_once():
    """Regression: a request must consume exactly one slot (was double-counted)."""
    from aichecker.checks.base import Budget

    budget = Budget(max_requests=3, max_tokens=1_000_000)
    for _ in range(3):
        assert budget.can_spend(10) is True
        budget.reserve_request()
        budget.add_tokens(100)
    assert budget.can_spend(10) is False, "4th request must be refused"
    assert budget.used_requests == 3
    assert budget.used_tokens == 300


def test_budget_token_cap_blocks():
    from aichecker.checks.base import Budget
    budget = Budget(max_requests=100, max_tokens=500)
    assert budget.can_spend(400) is True
    budget.reserve_request()
    budget.add_tokens(400)
    assert budget.can_spend(200) is False


# ------------------------------------------------------- discovery hardening
def test_panel_db_signatures_reject_unrelated_dbs(tmp_path):
    """Only distinctive table combinations count as a panel database."""
    import sqlite3
    from aichecker.discovery.local_files import _looks_like_panel_db

    plain = tmp_path / "plain.db"
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE channels(id INTEGER)")   # our own DB looks like this
    con.commit(); con.close()
    assert _looks_like_panel_db(str(plain)) is False

    oneapi = tmp_path / "one-api.db"
    con = sqlite3.connect(oneapi)
    con.execute("CREATE TABLE channels(id INTEGER)")
    con.execute("CREATE TABLE tokens(id INTEGER)")
    con.commit(); con.close()
    assert _looks_like_panel_db(str(oneapi)) is True

    sub2 = tmp_path / "sub2api.db"
    con = sqlite3.connect(sub2)
    con.execute("CREATE TABLE accounts(id INTEGER)")
    con.execute("CREATE TABLE subscriptions(id INTEGER)")
    con.commit(); con.close()
    assert _looks_like_panel_db(str(sub2)) is True


def test_own_database_is_excluded_from_scan(tmp_path):
    """The tool's own SQLite file must never be reported as a panel DB."""
    import sqlite3
    from aichecker.config import load_config, Config
    from aichecker.discovery import local_files

    cfg = load_config()
    own = tmp_path / "aichecker.db"
    con = sqlite3.connect(own)
    con.execute("CREATE TABLE channels(id INTEGER)")
    con.execute("CREATE TABLE tokens(id INTEGER)")   # deliberately panel-like
    con.commit(); con.close()
    cfg.data["storage"]["db_path"] = str(own)
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path)]
    cfg.data["discovery"]["max_file_scan_seconds"] = 5
    report = local_files.scan(cfg, None, None)
    paths = {d["path"] for d in report["databases"]}
    assert str(own) not in paths


def test_compose_instance_requires_listening_port(tmp_path, monkeypatch):
    """A compose file alone must not create a phantom instance."""
    from aichecker.config import load_config
    from aichecker.discovery import local_files

    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  new-api:\n"
        "    image: calciumion/new-api:latest\n"
        "    ports:\n      - '3999:3000'\n", encoding="utf-8")
    cfg = load_config()
    cfg.data["storage"]["db_path"] = str(tmp_path / "x.db")
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path)]
    cfg.data["discovery"]["max_file_scan_seconds"] = 5
    monkeypatch.setattr(local_files, "_port_listening", lambda h, p, t=0.6: False)
    report = local_files.scan(cfg, None, None)
    assert not [i for i in report["instances"] if ":3999" in str(i.get("base_url", ""))]
    compose_entries = [f for f in report["files"] if f.get("kind") == "compose"]
    assert compose_entries and compose_entries[0].get("unreachable_services")


def test_store_self_heals_deleted_database(tmp_path):
    """Deleting the SQLite file under a running service must not 500 forever."""
    import pathlib as _p
    from aichecker.config import load_config
    from aichecker.store import Store

    cfg = load_config()
    db = tmp_path / "self-heal.db"
    cfg.data["storage"]["db_path"] = str(db)
    store = Store(cfg)
    store.upsert_instance(kind="new-api", base_url="http://127.0.0.1:1")
    assert len(store.list_instances()) == 1
    _p.Path(db).unlink()                      # simulate external deletion
    assert store.list_instances() == []       # schema recreated, no exception
    store.upsert_instance(kind="new-api", base_url="http://127.0.0.1:1")
    assert len(store.list_instances()) == 1


def test_upsert_instance_merges_multilane_evidence(tmp_path):
    """A later, weaker discovery lane must not clobber stronger evidence."""
    from aichecker.config import load_config
    from aichecker.store import Store

    cfg = load_config()
    cfg.data["storage"]["db_path"] = str(tmp_path / "merge.db")
    store = Store(cfg)
    iid = store.upsert_instance(
        kind="sub2api", base_url="http://127.0.0.1:8080", title="", version="1.4.2",
        source="port-scan", confidence=1.0,
        evidence=[{"probe": "GET /health", "matched": True, "detail": "ok"}], meta={})
    same = store.upsert_instance(
        kind="sub2api", base_url="http://127.0.0.1:8080", title="panel", version="",
        source="config-file", confidence=0.7,
        evidence=[{"probe": "config.yaml", "matched": True, "detail": "database -> sub2api"}],
        meta={"config_path": "/x/config.yaml", "pg_dsn": "postgresql://u:p@h/db"})
    assert same == iid
    row = store.get_instance(iid)
    assert row["confidence"] == 1.0                      # max, not overwritten
    assert row["source"] == "port-scan"                  # stronger lane kept
    assert row["version"] == "1.4.2"                     # non-empty kept
    assert row["title"] == "panel"                       # filled in
    assert row["meta"]["config_path"].endswith("config.yaml")
    probes = {e["probe"] for e in row["evidence"]}
    assert {"GET /health", "config.yaml"} <= probes


def test_sub2api_pg_lane_empty_is_authoritative(monkeypatch):
    """Regression: an empty (but readable) usage_logs table must not fall back
    to the admin HTTP lane — live testing turned "no usage yet" into
    "login failed"."""
    from aichecker.adapters import sub2api as mod

    monkeypatch.setattr(mod, "_table_columns",
                        lambda dsn, table: {"id", "created_at"})
    monkeypatch.setattr(mod, "_pg_usage_logs", lambda dsn, since, limit: [])
    monkeypatch.setattr(mod, "_pg_accounts", lambda dsn: [])

    async def run():
        adapter = mod.Sub2ApiAdapter("http://127.0.0.1:1",
                                     config_path="", admin_key="")
        adapter.pg_dsn = "postgresql://u:p@127.0.0.1:1/db"
        logs = await adapter.recent_logs(0, 5)
        channels = await adapter.list_channels()
        return logs, channels, adapter.last_error

    import asyncio
    logs, channels, last_error = asyncio.run(run())
    assert logs == [] and channels == []
    assert "accounts 表为空" in (last_error or ""), last_error
