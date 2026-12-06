"""tools/panel_sync.py 测试：配置即开关，未点名绝不建目标。

全部用 monkeypatch 替换面板读取（``fetch_instance_accounts``），
用 ``tmp_path`` 下的临时 SQLite 与临时 YAML，不连真实面板、不污染仓库 ``data/``。

覆盖的硬性要求：
    1. 配置文件不存在 / accounts 为空 → 不创建任何 target、不创建 schedule；
    2. 配置点名 1 个账号 2 个模型、面板返回 2 个调度中账号 → 恰好 2 个 target；
       再跑一次不新增（幂等）；
    3. 面板返回的账号里 status=2（禁用）的账号即便被配置点名也不建目标。
另外覆盖：调度唯一性、取消点名后只禁用不禁删、全量运行幂等判定、报告导出、
``--parallel`` 滚动并发（并发上限/去重/超时/中断）、sync 前的面板库 db 自愈关联。
"""
from __future__ import annotations

import asyncio
import copy
import json
import pathlib
import sqlite3
import sys
import time
import types

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import panel_sync  # noqa: E402
from aichecker.config import DEFAULTS, Config  # noqa: E402
from aichecker.store import Store  # noqa: E402

PANEL_URL = "https://yyt.im"
PANEL_KIND = "sub2api"
UPSTREAM_URL = "https://api.deepseek.com"
UPSTREAM_KEY = "sk-test-key-1234567890"


# --------------------------------------------------------------- 测试夹具
def make_env(tmp_path: pathlib.Path) -> tuple[Config, Store]:
    """临时 Config + Store（SQLite 落在 tmp_path，绝不碰仓库 data/）。"""
    data = copy.deepcopy(DEFAULTS)
    data["storage"]["db_path"] = str(tmp_path / "aichecker.db")
    data["storage"]["evidence_dir"] = str(tmp_path / "evidence")
    cfg = Config(data)
    cfg.ensure_dirs()
    return cfg, Store(cfg)


def add_instance(store: Store, kind: str = PANEL_KIND, base_url: str = PANEL_URL,
                 **meta: object) -> int:
    return store.upsert_instance(kind=kind, base_url=base_url, title="test-panel",
                                 source="test", confidence=0.9, meta=dict(meta))


def make_account(account_id: int, name: str, status: object = "active",
                 models: list[str] | None = None, **overrides: object) -> dict:
    """sub2api 形状的账号（带可直连上游的 credentials）。"""
    account = {
        "id": account_id,
        "name": name,
        "platform": "deepseek",
        "type": "apikey",
        "status": status,
        "credentials": {"api_key": UPSTREAM_KEY, "base_url": UPSTREAM_URL},
        "extra": {"models": list(models or ["deepseek-flash-offpeak"])},
    }
    account.update(overrides)
    return account


def fake_fetch(accounts: list[dict], calls: list | None = None):
    """生成 panel_sync.fetch_instance_accounts 的替身（不连面板）。"""
    async def _fetch(instance: dict) -> tuple[list[dict], str]:
        if calls is not None:
            calls.append(instance.get("id"))
        return [copy.deepcopy(a) for a in accounts], ""
    return _fetch


def write_config(tmp_path: pathlib.Path, accounts: list[dict],
                 defaults: dict | None = None) -> pathlib.Path:
    """写一份临时 check_models.yaml，返回路径。"""
    payload = {
        "version": 1,
        "defaults": defaults if defaults is not None else {
            "panels": ["new-api", "one-api", "sub2api"],
            "suite_full": ["fingerprint", "identity"],
            "suite_patrol": ["consistency", "token_audit"],
            "interval_minutes": 30,
            "protocol": "openai_chat",
        },
        "accounts": accounts,
    }
    path = tmp_path / "check_models.yaml"
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    return path


def run_sync(cfg: Config, store: Store, conf: dict, **kwargs) -> dict:
    options = dict(do_discover=False, dry_run=False, dump_accounts=False,
                   limit=0, log=lambda _message: None)
    options.update(kwargs)
    return asyncio.run(panel_sync.sync(cfg, store, conf, **options))


def load_conf(path: pathlib.Path) -> tuple[dict, str]:
    return panel_sync.load_panel_config(path)


def target_account_ids(store: Store) -> list[tuple[str, str]]:
    return [(str(t["model"]), str(panel_sync._as_dict(t["extra"]).get("account_id")))
            for t in store.list_targets(enabled_only=False)]


# ============================================== 1) 配置可用性 / 扫描总开关
def test_missing_config_file_creates_nothing(tmp_path, monkeypatch):
    """配置文件不存在 → 不读面板、不建 target、不建 schedule（安全边界）。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    calls: list = []
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(1, "acct-1")], calls))

    conf, reason = load_conf(tmp_path / "does-not-exist.yaml")
    assert conf == {} and reason
    assert "配置文件不存在" in reason

    report = run_sync(cfg, store, conf, config_reason=reason)
    assert store.list_targets(enabled_only=False) == []
    assert store.list_schedules() == []
    assert calls == []                                    # 连面板都没读
    assert report["targets_created"] == 0
    assert report["config_valid"] is False                # JSON 里能看出"配置无效"
    assert report["scan_enabled"] is True                 # 默认 true，只是配置不可用
    assert panel_sync.SKIP_EMPTY_CONFIG in report["skip_histogram"]

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("配置：不可读/缺失" in line for line in logs)


def test_empty_accounts_list_still_scans_without_seeding(tmp_path, monkeypatch):
    """accounts 为空 = 没有目标被预启用（不是关闭扫描）：照常扫描、建 disabled 目标。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    calls: list = []
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(1, "acct-1", models=["m-1"])], calls))

    config_path = write_config(tmp_path, [])
    conf, reason = load_conf(config_path)
    assert reason == ""                                   # 空名单不是"配置无效"
    assert conf.get("defaults")                           # 配置本身有效

    report = run_sync(cfg, store, conf)
    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 1 and targets[0]["enabled"] == 0   # 建了，但待人工确认
    assert calls and calls[0] == 1                        # 面板照常扫描
    assert report["config_valid"] is True
    assert report["scan_enabled"] is True
    assert report["allowlist_entries"] == 0
    assert report["targets_created"] == 1
    assert report["targets_created_pending"] == 1
    assert report["targets_created_enabled"] == 0
    assert any("预启用" in note for note in report["notes"])
    assert store.list_schedules() == []                   # 无启用目标 → 无调度

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("预启用名单为空（0 条）" in line for line in logs)


def test_scan_enabled_false_is_explicit_off_switch(tmp_path, monkeypatch, capsys):
    """defaults.scan_enabled=false：不扫不建；--list/--enable 等显式操作仍可用。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    calls: list = []
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(1, "acct-1", models=["m-1"])], calls))
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)

    config_path = write_config(
        tmp_path, [{"match": "acct-1", "models": ["*"]}],
        defaults={"panels": ["sub2api"], "suite_patrol": ["consistency"],
                  "interval_minutes": 30, "scan_enabled": False})
    conf, reason = load_conf(config_path)
    assert reason == ""

    report = run_sync(cfg, store, conf)
    assert calls == []                                    # 不读面板
    assert store.list_targets(enabled_only=False) == []    # 不建目标
    assert report["config_valid"] is True                 # 配置有效，只是扫描关闭
    assert report["scan_enabled"] is False
    assert report["skip_histogram"][panel_sync.SKIP_SCAN_DISABLED] == 1
    assert any("scan_enabled" in note for note in report["notes"])

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("扫描已关闭" in line and "config_valid" not in line for line in logs)

    # 显式操作仍可用：预置一个目标 → --list / --enable
    target_id = store.add_target(instance_id=instance_id, name="acct-1:m-1",
                                 protocol="openai_chat", base_url=UPSTREAM_URL,
                                 api_key=UPSTREAM_KEY, model="m-1", enabled=False,
                                 extra={"source": panel_sync.TARGET_SOURCE,
                                        "account_id": "1", "account_name": "acct-1",
                                        "account_type": "apikey", "model": "m-1"})
    code = panel_sync.main(["--config", str(config_path), "--no-discover",
                            "--json", "--list"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["config_valid"] is True
    assert payload["sync"]["scan_enabled"] is False
    assert [item["target_id"] for item in payload["listed"]] == [target_id]

    code = panel_sync.main(["--config", str(config_path), "--no-discover",
                            "--json", "--enable"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["enable"]["enabled"] == 1
    assert store.get_target(target_id)["enabled"] == 1
    assert store.list_schedules()[0]["target_ids"] == [target_id]


def test_scan_disabled_apply_allowlist_still_recomputes(tmp_path, monkeypatch):
    """scan_enabled=false 时 --apply-allowlist 仍按名单重算（只改已有目标，不新建）。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, PANEL_URL,
                                                 models=["m-1", "m-2"])]))
    target_id = store.add_target(instance_id=instance_id, name="old",
                                 protocol="openai_chat", base_url=UPSTREAM_URL,
                                 api_key=UPSTREAM_KEY, model="m-1", enabled=0,
                                 extra={"source": panel_sync.TARGET_SOURCE,
                                        "account_id": "11", "model": "m-1"})
    config_path = write_config(
        tmp_path, [{"match": PANEL_URL, "models": ["m-1"]}],
        defaults={"panels": ["sub2api"], "suite_patrol": ["consistency"],
                  "interval_minutes": 30, "scan_enabled": False})
    conf, _ = load_conf(config_path)

    report = run_sync(cfg, store, conf, apply_allowlist=True)
    assert report["config_valid"] is True
    assert report["scan_enabled"] is False
    assert report["models_total"] == 0                    # scan 关闭：不建目标
    assert report["apply_allowlist"]["enabled"] == 1
    assert store.get_target(target_id)["enabled"] == 1    # 只改 enabled，无新建
    assert len(store.list_targets(enabled_only=False)) == 1
    assert store.list_schedules()[0]["target_ids"] == [target_id]


# ============ 2) 合格账号 × 全部声明模型 → 每模型一个目标（默认待确认）
def test_all_declared_models_create_targets_and_is_idempotent(tmp_path, monkeypatch):
    """账号声明的每个模型各建一个目标；命中预启用名单的启用，其余待人工确认。

    账号名按真实面板的形状写成上游 URL（见 check_models.yaml 的 match 示例）。
    """
    cfg, store = make_env(tmp_path)
    add_instance(store)
    accounts = [make_account(11, PANEL_URL,
                             models=["deepseek-flash-offpeak", "deepseek-v4.1-flash"]),
                make_account(12, "https://other.example")]
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch(accounts))

    config_path = write_config(tmp_path, [
        {"match": PANEL_URL, "models": ["*"]},
    ])
    conf, reason = load_conf(config_path)
    assert reason == ""

    first = run_sync(cfg, store, conf)
    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 3                              # 账号11×2 模型 + 账号12×1 模型
    assert sorted(target_account_ids(store)) == [
        ("deepseek-flash-offpeak", "11"), ("deepseek-flash-offpeak", "12"),
        ("deepseek-v4.1-flash", "11")]
    by_account = {panel_sync._as_dict(t["extra"])["account_id"]: t for t in targets}
    assert by_account["11"]["enabled"] == 1               # "*" 通配：账号 11 全部启用
    assert by_account["12"]["enabled"] == 0               # 未点名 → 待人工确认
    assert all(t["base_url"] == UPSTREAM_URL and t["api_key"] == UPSTREAM_KEY
               for t in targets)
    assert all(panel_sync._as_dict(t["extra"])["source"] == "panel_sync" for t in targets)
    assert all(panel_sync._as_dict(t["extra"])["account_type"] == "apikey"
               for t in targets)
    assert {panel_sync._as_dict(t["extra"])["config_match"] for t in targets
            if panel_sync._as_dict(t["extra"])["account_id"] == "11"} == {PANEL_URL}
    assert first["targets_created"] == 3
    assert first["targets_created_enabled"] == 2
    assert first["targets_created_pending"] == 1
    assert first["models_total"] == 3

    enabled_ids = sorted(t["id"] for t in targets
                         if panel_sync._as_dict(t["extra"])["account_id"] == "11")
    schedules = store.list_schedules()
    assert len(schedules) == 1                            # 唯一一条调度
    assert panel_sync.SCHEDULE_TAG in schedules[0]["suite"]
    assert "consistency" in schedules[0]["suite"]
    assert sorted(schedules[0]["target_ids"]) == enabled_ids   # 调度只含启用目标
    assert schedules[0]["interval_minutes"] == 30
    first_schedule_id = schedules[0]["id"]

    second = run_sync(cfg, store, conf)                   # 幂等：再跑一次
    assert len(store.list_targets(enabled_only=False)) == 3
    assert second["targets_created"] == 0
    assert second["targets_reused"] == 3
    assert [t["id"] for t in store.list_targets(enabled_only=False)] == \
        [t["id"] for t in targets]
    schedules = store.list_schedules()
    assert len(schedules) == 1 and schedules[0]["id"] == first_schedule_id
    assert sorted(schedules[0]["target_ids"]) == enabled_ids


def test_named_by_account_name_and_protocol_override(tmp_path, monkeypatch):
    """match 也可以用账号名；账号项 protocol 覆盖 defaults.protocol。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(
        panel_sync, "fetch_instance_accounts",
        fake_fetch([make_account(21, "claude-pool"),
                    make_account(22, "un-named", extra={"models": []})]))

    config_path = write_config(tmp_path, [
        {"match": "CLAUDE-POOL", "models": ["deepseek-flash-offpeak"],
         "protocol": "anthropic_messages"},
    ])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 1                     # un-named 未声明模型 → 不建目标
    assert targets[0]["model"] == "deepseek-flash-offpeak"
    assert targets[0]["protocol"] == "anthropic_messages"
    assert report["skip_histogram"][panel_sync.SKIP_NO_MODELS] == 1


def test_panel_kind_not_in_defaults_is_ignored(tmp_path, monkeypatch):
    """kind 未命中 defaults.panels 的实例整体跳过。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="some-other-panel", base_url="https://other.example")
    calls: list = []
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(1, "acct")], calls))

    config_path = write_config(tmp_path, [{"match": "acct", "models": ["m-1"]}])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    assert store.list_targets(enabled_only=False) == []
    assert calls == []
    assert report["instances_selected"] == 0


# ================================== 3) status=2（禁用）即便被点名也不建目标
def test_disabled_account_named_in_config_gets_no_target(tmp_path, monkeypatch):
    """status=2 / schedulable=False / 限流标记：被配置点名也不建目标。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    disabled_newapi = make_account(31, "disabled-channel", status=2)
    disabled_sched = make_account(32, "unschedulable", status="active",
                                  schedulable=False)
    rate_limited = make_account(33, "rate-limited", status="active",
                                extra={"models": ["m-1"], "rate_limited": True})
    healthy = make_account(34, "healthy", status=1)
    monkeypatch.setattr(
        panel_sync, "fetch_instance_accounts",
        fake_fetch([disabled_newapi, disabled_sched, rate_limited, healthy]))

    config_path = write_config(tmp_path, [
        {"match": "disabled-channel", "models": ["m-1"]},
        {"match": "unschedulable", "models": ["m-1"]},
        {"match": "rate-limited", "models": ["m-1"]},
        {"match": "healthy", "models": ["*"]},
    ])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 1                              # 只有 healthy 建了目标
    assert panel_sync._as_dict(targets[0]["extra"])["account_id"] == "34"
    assert targets[0]["enabled"] == 1                     # "*" 通配 → 启用

    # 被点名的禁用账号有明确记录（不静默跳过）
    not_scheduling = [s for s in report["skipped"]
                      if s["reason"] == panel_sync.SKIP_NOT_SCHEDULING]
    assert sorted(s["account_id"] for s in not_scheduling) == ["31", "32", "33"]
    assert all(s["detail"] for s in not_scheduling)
    assert report["skip_histogram"][panel_sync.SKIP_NOT_SCHEDULING] == 3
    assert report["accounts_scheduling"] == 1             # 账号总数 4、调度中仅 1

    # 调度只覆盖真正启用的目标
    schedules = store.list_schedules()
    assert len(schedules) == 1
    assert schedules[0]["target_ids"] == [targets[0]["id"]]


def test_account_without_credentials_is_reported(tmp_path, monkeypatch):
    """账号被点名但缺凭据 → 记录原因，不静默跳过、不建目标。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    no_creds = make_account(41, "no-creds", credentials={}, platform="unknownplat")
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([no_creds]))

    config_path = write_config(tmp_path, [{"match": "no-creds", "models": ["m-1"]}])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    assert store.list_targets(enabled_only=False) == []
    assert store.list_schedules() == []                   # 无目标 → 不建空调度
    assert report["skip_histogram"][panel_sync.SKIP_NO_PLAN] == 1
    assert report["skipped"] and "base_url" in report["skipped"][0]["detail"]


# ================= 回归保护：sync 永不覆盖人工启停（--apply-allowlist 才重算）
def test_sync_never_overwrites_enabled_only_apply_allowlist_does(tmp_path, monkeypatch):
    """名单删掉后旧目标保持原 enabled；--apply-allowlist 才按当前配置重算启停。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, PANEL_URL, models=["m-1", "m-2"])]))

    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["*"]}])
    conf, _ = load_conf(config_path)
    run_sync(cfg, store, conf)
    rows = {t["model"]: t for t in store.list_targets(enabled_only=False)}
    assert set(rows) == {"m-1", "m-2"}
    assert all(t["enabled"] == 1 for t in rows.values())

    # 人工在 Web/CLI 停用 m-2：sync 不得把它改回来（enabled 是运行时唯一权威）
    store.update_target(rows["m-2"]["id"], enabled=0)
    run_sync(cfg, store, conf)
    assert store.get_target(rows["m-1"]["id"])["enabled"] == 1
    assert store.get_target(rows["m-2"]["id"])["enabled"] == 0

    # 配置里删掉该账号（不再命中名单）：旧目标 enabled 保持不变（旧语义会禁用）
    config_path = write_config(tmp_path, [{"match": "https://someone-else", "models": ["*"]}])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)
    assert report["targets_disabled"] == 0                # 不再有"取消点名即禁用"
    assert store.get_target(rows["m-1"]["id"])["enabled"] == 1
    assert store.get_target(rows["m-2"]["id"])["enabled"] == 0
    assert store.list_schedules()[0]["target_ids"] == [rows["m-1"]["id"]]

    # --apply-allowlist：未命中 → 停用（显式重算，仅 panel_sync 目标）
    allow = run_sync(cfg, store, conf, apply_allowlist=True)
    assert allow["apply_allowlist"]["disabled"] == 1
    assert store.get_target(rows["m-1"]["id"])["enabled"] == 0
    schedule = store.list_schedules()[0]
    assert schedule["enabled"] == 0 and schedule["target_ids"] == []

    # 重新命中名单（只点名 m-1）→ 只启用 m-1
    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["m-1"]}])
    conf, _ = load_conf(config_path)
    run_sync(cfg, store, conf, apply_allowlist=True)
    assert store.get_target(rows["m-1"]["id"])["enabled"] == 1
    assert store.get_target(rows["m-2"]["id"])["enabled"] == 0
    assert store.list_schedules()[0]["target_ids"] == [rows["m-1"]["id"]]

    # 手工/UI 目标（非 panel_sync）不受 apply-allowlist 影响
    manual_id = store.add_target(name="manual:keep", protocol="openai_chat",
                                 base_url="https://manual.example", api_key="sk-m",
                                 model="m-9", enabled=True,
                                 extra={"source": "manual"})
    run_sync(cfg, store, conf, apply_allowlist=True)
    assert store.get_target(manual_id)["enabled"] == 1


# ====================================================== 判定函数单元测试
@pytest.mark.parametrize("value,expected", [
    (1, True), ("1", True), (True, True), ("enabled", True), ("active", True),
    (2, False), (3, False), ("2", False), (0, False), (False, False),
    ("disabled", False), ("inactive", False), ("error", False), ("banned", False),
])
def test_flag_shapes(value, expected):
    """status 的多种形状都要能判定。"""
    assert panel_sync.account_scheduling_state({"status": value})[0] is expected


def test_scheduling_state_tolerant_variants():
    """schedulable / 负面标记 / 无字段 的宽容判定。"""
    assert panel_sync.account_scheduling_state({"schedulable": True})[0] is True
    assert panel_sync.account_scheduling_state({"schedulable": "schedulable"})[0] is True
    assert panel_sync.account_scheduling_state({"schedulable": "unschedulable"})[0] is False
    assert panel_sync.account_scheduling_state({"schedulable": False})[0] is False
    assert panel_sync.account_scheduling_state(
        {"status": "active", "rate_limited": True})[0] is False
    assert panel_sync.account_scheduling_state(
        {"status": "active", "extra": {"overloaded": "true"}})[0] is False
    assert panel_sync.account_scheduling_state({"status": "active", "expired": 1})[0] is False
    assert panel_sync.account_scheduling_state({"id": 1, "name": "x"})[0] is True
    assert panel_sync.account_scheduling_state(
        {"status": "active", "schedulable": "unschedulable"})[0] is False
    # new-api 渠道 status 是字符串 "1"（数据库中）
    assert panel_sync.account_scheduling_state({"status": "1"})[0] is True
    assert panel_sync.account_scheduling_state({"status": ""})[0] is True


def test_panel_selected_substring_and_case():
    assert panel_sync.panel_selected("sub2api", ["new-api", "one-api", "sub2api"])
    assert panel_sync.panel_selected("New-API", ["new-api"])
    assert panel_sync.panel_selected("new-api-fork", ["new-api"])
    assert not panel_sync.panel_selected("sub2api", [])
    assert not panel_sync.panel_selected("", ["sub2api"])


def test_account_matches_ignores_case_and_uses_account_texts():
    account = make_account(1, "yyt-pool-1")
    assert panel_sync.account_matches(account, "YYT-POOL-1")            # 大写
    assert panel_sync.account_matches(account, "pool")                  # 子串
    assert panel_sync.account_matches(account, "https://api.deepseek.com")  # 账号 base_url
    assert panel_sync.account_matches(account, "api.deepseek.com")
    assert not panel_sync.account_matches(account, "other-panel")
    assert not panel_sync.account_matches(account, "")        # 空 match 不命中任何人


def test_panel_url_alone_does_not_match_every_account(tmp_path, monkeypatch):
    """防误伤：match 只比对账号行；用面板地址当 match 时不会**预启用**无关账号。"""
    account = make_account(1, "https://some-upstream.example")           # 名字不含面板域
    assert not panel_sync.account_matches(account, PANEL_URL)
    assert panel_sync.account_matches({"name": PANEL_URL}, PANEL_URL)    # 名字就是该 URL → 命中

    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([account]))
    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["m-1"]}])
    conf, _ = load_conf(config_path)
    run_sync(cfg, store, conf)
    # 新语义：未点名也会建目标，但一律"待人工确认"（disabled、config_match 为空）
    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 1 and targets[0]["enabled"] == 0
    assert panel_sync._as_dict(targets[0]["extra"])["config_match"] == ""
    assert store.list_schedules() == []                   # 无启用目标 → 不创建调度


# =================================================== 调度维护 / dry-run
def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, PANEL_URL)]))
    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["m-1"]}])
    conf, _ = load_conf(config_path)

    report = run_sync(cfg, store, conf, dry_run=True)
    assert report["targets_created"] == 1                 # 报告里说"将新建"
    assert store.list_targets(enabled_only=False) == []    # 但没写库
    assert store.list_schedules() == []


def test_schedule_is_single_and_pauses_when_no_targets(tmp_path):
    """调度维护：唯一一条、可更新；无目标时暂停而不是新建。"""
    cfg, store = make_env(tmp_path)
    first = panel_sync.manage_schedule(store, [1, 2], ["consistency"], 30)
    assert first["created"] and first["target_count"] == 2
    schedule = store.list_schedules()[0]
    assert schedule["target_ids"] == [1, 2]
    assert panel_sync.SCHEDULE_TAG in schedule["suite"]

    same = panel_sync.manage_schedule(store, [1, 2], ["consistency"], 30)
    assert same["id"] == first["id"] and same["created"] is False
    assert len(store.list_schedules()) == 1

    updated = panel_sync.manage_schedule(store, [2, 3, 4], ["consistency", "billing"], 15)
    assert updated["id"] == first["id"] and updated["changed"] is True
    assert len(store.list_schedules()) == 1
    schedule = store.list_schedules()[0]
    assert schedule["target_ids"] == [2, 3, 4]
    assert schedule["interval_minutes"] == 15

    paused = panel_sync.manage_schedule(store, [], ["consistency"], 15)
    assert paused["id"] == first["id"]
    assert len(store.list_schedules()) == 1               # 不新建
    assert store.list_schedules()[0]["enabled"] == 0      # 暂停


# ============================== full-run 幂等判定 / 报告导出（均不触网）
def test_full_run_requires_suite_full_and_is_idempotent(tmp_path):
    """full_run：suite_full 缺失 → 报错；已有同 suite 运行 → 不重复跑。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = store.add_target(instance_id=instance_id, name="t", protocol="openai_chat",
                                base_url=UPSTREAM_URL, api_key=UPSTREAM_KEY, model="m-1",
                                extra={"source": panel_sync.TARGET_SOURCE,
                                       "account_id": "11", "model": "m-1"})

    empty = asyncio.run(panel_sync.full_run(cfg, store, {}, log=lambda _m: None))
    assert empty["errors"] and empty["ran"] == []

    conf = {"defaults": {"suite_full": ["fingerprint", "identity"],
                         "suite_patrol": ["consistency"]}}
    dry = asyncio.run(panel_sync.full_run(cfg, store, conf, dry_run=True,
                                          log=lambda _m: None))
    assert dry["would_run"] == [target_id]                # dry-run 不跑、只预告

    run_id = store.create_run(target_id, ["identity", "fingerprint"], {})
    store.update_run(run_id, status="done", finished_at=1.0, summary={"overall_status": "pass"})
    assert panel_sync.find_blocking_run(store, target_id, ["fingerprint", "identity"])
    assert panel_sync.find_blocking_run(store, target_id, ["identity"]) is None

    dry = asyncio.run(panel_sync.full_run(cfg, store, conf, dry_run=True,
                                          log=lambda _m: None))
    assert dry["would_run"] == []                         # 已有同 suite → 幂等跳过


def test_export_reports_writes_payload_and_index(tmp_path):
    """导出 finished runs：结构对齐 /api/runs/{id}/export，并维护 index.json。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = store.add_target(instance_id=instance_id, name="t", protocol="openai_chat",
                                base_url=UPSTREAM_URL, api_key=UPSTREAM_KEY, model="m-1",
                                extra={"source": panel_sync.TARGET_SOURCE})
    run_id = store.create_run(target_id, ["identity"], {"overrides": {}})
    store.update_run(run_id, status="done", finished_at=123.0, started_at=100.0,
                     summary={"overall_status": "warn"})
    store.add_result(run_id, "identity", "身份一致性", "warn", 60.0, 0.8, "s",
                     {"k": "v"}, 12, 1, 2)
    store.add_finding(run_id, target_id, instance_id, "identity", "warn", "cat",
                      "标题", "细节", {"e": 1})
    store.add_probe_record(run_id=run_id, target_id=target_id, probe_id="p1",
                           protocol="openai_chat", model="m-1", ok=True)
    unfinished = store.create_run(target_id, ["identity"], {})       # queued：不导出

    report = panel_sync.export_reports(cfg, store, log=lambda _m: None)
    assert report["exported"] == [run_id]
    reports_dir = pathlib.Path(cfg.evidence_dir) / panel_sync.REPORT_DIR_NAME
    payload = json.loads((reports_dir / f"run-{run_id}.json").read_text(encoding="utf-8"))
    assert set(payload) == {"exported_at", "tool", "run", "results", "findings", "probes"}
    assert payload["tool"].startswith("aichecker ")
    assert payload["run"]["id"] == run_id
    assert len(payload["results"]) == 1 and len(payload["findings"]) == 1
    assert len(payload["probes"]) == 1
    index = json.loads((reports_dir / "index.json").read_text(encoding="utf-8"))
    assert index["count"] == 1
    assert index["reports"][0]["run_id"] == run_id
    assert index["reports"][0]["file"] == f"run-{run_id}.json"
    assert not (reports_dir / f"run-{unfinished}.json").exists()

    again = panel_sync.export_reports(cfg, store, log=lambda _m: None)
    assert again["exported"] == []                        # 幂等：不重复导出
    assert again["skipped"] == 1


# ============================================================ CLI 冒烟
def test_cli_dry_run_json_output(tmp_path, monkeypatch, capsys):
    """main()：--dry-run --json 走通全链路，且不写库。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, PANEL_URL)]))
    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["m-1"]}])

    code = panel_sync.main(["--config", str(config_path), "--no-discover",
                            "--dry-run", "--json"])
    out = capsys.readouterr().out
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "{")
    end = max(i for i, line in enumerate(lines) if line.strip() == "}")
    payload = json.loads("\n".join(lines[start:end + 1]))

    assert code == 0
    assert payload["sync"]["targets_created"] == 1
    assert payload["sync"]["config_accounts"] == 1
    assert store.list_targets(enabled_only=False) == []
    assert store.list_schedules() == []


def test_cli_missing_config_exits_cleanly(tmp_path, monkeypatch, capsys):
    """main()：配置缺失 → 明确提示、退出码 0、不建目标。"""
    cfg, store = make_env(tmp_path)
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)

    code = panel_sync.main(["--config", str(tmp_path / "nope.yaml"), "--no-discover"])
    out = capsys.readouterr().out
    assert code == 0
    assert "配置文件不存在" in out
    assert store.list_targets(enabled_only=False) == []
    assert store.list_schedules() == []


def test_resolve_config_path_prefers_cwd_then_project_root(tmp_path):
    """--config 相对路径先按 cwd，找不到再回退项目根；绝对路径原样返回。"""
    absolute = tmp_path / "x.yaml"
    assert panel_sync.resolve_config_path(str(absolute)) == absolute
    missing = "no/such/dir/check_models.yaml"
    assert panel_sync.resolve_config_path(missing) == pathlib.Path(missing)


# =================================================================== 假引擎
class FakeParallelEngine:
    """可控假引擎（不连网）：start_run 建 running run，delay 后由后台任务收尾为 done。

    记录：
        * ``peak``    —— 同时"在跑"（已启动未收尾）的最大 run 数 → 验证并发上限；
        * ``started`` —— start_run 启动过的 target_id（有重复即重复启动）；
        * ``waited``  —— 串行 run_and_wait 走过的 target_id（验证默认串行语义）；
        * ``stuck``   —— 永不完成的 target（验证单 run 超时）；
        * ``fail_at`` —— 第 N 次启动时抛 KeyboardInterrupt（验证 Ctrl-C 记录）；
        * ``boom_at`` —— 第 N 次启动时抛普通异常（验证单个目标启动失败不拖垮整批）。
    """

    instances: list["FakeParallelEngine"] = []

    def __init__(self, cfg: Config, store: Store, delay: float = 0.02,
                 stuck: tuple[int, ...] = (), fail_at: int = 0,
                 boom_at: int = 0) -> None:
        self.cfg, self.store, self.delay = cfg, store, delay
        self.stuck = {int(t) for t in stuck}
        self.fail_at = int(fail_at)
        self.boom_at = int(boom_at)
        self.attempts = 0
        self.active: set[int] = set()
        self.peak = 0
        self.started: list[int] = []
        self.canceled: list[int] = []
        self.waited: list[int] = []
        FakeParallelEngine.instances.append(self)

    def _create(self, target_id: int, suite) -> int:
        run_id = self.store.create_run(int(target_id), list(suite or []), {})
        self.store.update_run(run_id, status="running", started_at=time.time())
        self.active.add(run_id)
        self.started.append(int(target_id))
        self.peak = max(self.peak, len(self.active))
        return run_id

    def _mark_done(self, run_id: int) -> None:
        self.store.update_run(run_id, status="done", finished_at=time.time(),
                              summary={"overall_status": "pass"})
        self.active.discard(run_id)

    def start_run(self, target_id, suite=None, config_overrides=None, adapter_creds=None):
        self.attempts += 1
        if self.fail_at and self.attempts == self.fail_at:
            raise KeyboardInterrupt
        if self.boom_at and self.attempts == self.boom_at:
            raise RuntimeError("启动就炸了")
        run_id = self._create(target_id, suite)
        if int(target_id) not in self.stuck:
            asyncio.get_running_loop().create_task(self._finish(run_id))
        return run_id

    async def _finish(self, run_id: int) -> None:
        await asyncio.sleep(self.delay)
        self._mark_done(run_id)

    async def run_and_wait(self, target_id, suite=None, config_overrides=None,
                           adapter_creds=None, timeout_s=1800.0, poll_s=0.4) -> int:
        run_id = self._create(target_id, suite)
        await asyncio.sleep(self.delay)
        self._mark_done(run_id)
        self.waited.append(int(target_id))
        return run_id

    def cancel(self, run_id: int) -> bool:
        self.canceled.append(run_id)
        self.active.discard(run_id)
        return True


def install_fake_engine(monkeypatch, engine_factory) -> None:
    """把 aichecker.engine.runner 换成假模块（本验证环境没装 pydantic，真引擎导不进来）。"""
    module = types.ModuleType("aichecker.engine.runner")
    module.Engine = engine_factory
    module.risk_grade = lambda *_args, **_kwargs: "low"
    monkeypatch.setitem(sys.modules, "aichecker.engine.runner", module)


def install_fake_discovery(monkeypatch) -> None:
    """让 sync(do_discover=True) 走一次假的 discover_all（不真扫端口/文件系统）。"""
    module = types.ModuleType("aichecker.discovery.scanner")

    async def _discover_all(cfg, store):
        return {"instances": [], "databases": [], "errors": []}

    module.discover_all = _discover_all
    monkeypatch.setitem(sys.modules, "aichecker.discovery.scanner", module)


def add_panel_target(store: Store, instance_id: int, model: str = "m-1") -> int:
    return store.add_target(instance_id=instance_id, name=f"t-{model}",
                            protocol="openai_chat", base_url=UPSTREAM_URL,
                            api_key=UPSTREAM_KEY, model=model,
                            extra={"source": panel_sync.TARGET_SOURCE,
                                   "account_id": "11", "model": model})


FULL_CONF = {"defaults": {"suite_full": ["fingerprint", "identity"],
                          "suite_patrol": ["consistency"]}}


def run_full_run(cfg: Config, store: Store, conf: dict, *, guard_s: float = 20.0,
                 **kwargs) -> dict:
    """执行 full_run，外加一道时间上限（实现回归时测试快速失败，而不是挂住）。"""
    return asyncio.run(asyncio.wait_for(panel_sync.full_run(cfg, store, conf, **kwargs),
                                        guard_s))


def make_fake_panel_db(tmp_path: pathlib.Path, system_name: str = "one api",
                       subdir: str = "one-api",
                       filename: str = "one-api.db") -> pathlib.Path:
    """建一个最小面板 SQLite（options 表 + system_name），供真实 link() 判种类。"""
    db_dir = tmp_path / "panels" / subdir
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / filename
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE options (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO options (key, value) VALUES ('system_name', ?)",
                (system_name,))
    con.commit()
    con.close()
    return db_path


# ================================================================ 并行全量
def test_full_run_parallel_caps_concurrency_and_skips_done(tmp_path, monkeypatch):
    """--parallel 3：最多 3 个同时在跑、滚动补充、每个目标只启动一次；
    已有同 suite done 运行的目标被跳过。"""
    cfg, store = make_env(tmp_path)
    monkeypatch.setattr(panel_sync, "PARALLEL_POLL_S", 0.005)
    instance_id = add_instance(store)
    target_ids = [add_panel_target(store, instance_id, f"m-{i}") for i in range(5)]
    done_run = store.create_run(target_ids[0], ["identity", "fingerprint"], {})
    store.update_run(done_run, status="done", finished_at=1.0,
                     summary={"overall_status": "pass"})

    FakeParallelEngine.instances.clear()
    install_fake_engine(monkeypatch, FakeParallelEngine)
    logs: list[str] = []
    report = run_full_run(cfg, store, FULL_CONF, parallel=3, log=logs.append)

    engine = FakeParallelEngine.instances[-1]
    pending = target_ids[1:]
    assert engine.peak == 3                                    # 并发上限（不多不少）
    assert sorted(engine.started) == sorted(pending)            # 全部被启动
    assert len(engine.started) == len(set(engine.started))      # 且无重复启动
    assert len(engine.started) == len(pending)
    assert [item["target_id"] for item in report["skipped"]] == [target_ids[0]]
    assert report["parallel"] == 3 and report["interrupted"] is False
    assert {item["target_id"] for item in report["ran"]} == set(pending)
    assert all(set(item) == {"target_id", "run_id", "status", "overall_status"}
               for item in report["ran"])
    assert all(item["status"] == "done" and item["overall_status"] == "pass"
               for item in report["ran"])
    assert all((store.get_run(item["run_id"]) or {}).get("status") == "done"
               for item in report["ran"])
    assert any("开始" in line and "target #" in line for line in logs)
    assert any("完成" in line and "status=done" in line for line in logs)


def test_full_run_default_is_still_serial(tmp_path, monkeypatch):
    """不传 --parallel（默认 1）时保持原有串行语义：逐个 run_and_wait。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_ids = [add_panel_target(store, instance_id, f"m-{i}") for i in range(2)]

    FakeParallelEngine.instances.clear()
    install_fake_engine(monkeypatch, FakeParallelEngine)
    report = run_full_run(cfg, store, FULL_CONF, log=lambda _m: None)

    engine = FakeParallelEngine.instances[-1]
    assert engine.waited == target_ids                          # 串行走的 run_and_wait
    assert engine.peak == 1
    assert report["parallel"] == 1
    assert len(report["ran"]) == 2
    assert all(item["status"] == "done" for item in report["ran"])


def test_full_run_parallel_timeout_does_not_fail_batch(tmp_path, monkeypatch):
    """单个 run 超过 RUN_TIMEOUT_S → 该目标标 timeout；其余照常完成，不判整批失败。"""
    cfg, store = make_env(tmp_path)
    monkeypatch.setattr(panel_sync, "PARALLEL_POLL_S", 0.005)
    monkeypatch.setattr(panel_sync, "RUN_TIMEOUT_S", 0.5)
    instance_id = add_instance(store)
    target_ids = [add_panel_target(store, instance_id, f"m-{i}") for i in range(4)]
    stuck = target_ids[1]

    FakeParallelEngine.instances.clear()
    install_fake_engine(monkeypatch,
                        lambda cfg_, store_: FakeParallelEngine(
                            cfg_, store_, delay=0.005, stuck=(stuck,)))
    logs: list[str] = []
    report = run_full_run(cfg, store, FULL_CONF, parallel=2, log=logs.append)

    engine = FakeParallelEngine.instances[-1]
    by_target = {item["target_id"]: item for item in report["ran"]}
    assert sorted(by_target) == sorted(target_ids)              # 每个目标都有汇总
    assert by_target[stuck]["status"] == "timeout"
    assert by_target[stuck]["overall_status"] is None
    assert all(by_target[tid]["status"] == "done" for tid in target_ids if tid != stuck)
    assert report["errors"] == []                               # 超时 ≠ 整批失败
    assert engine.canceled == [by_target[stuck]["run_id"]]      # 超时的 run 请求取消
    assert len(engine.started) == len(target_ids)               # 队列仍被跑完
    assert any("timeout" in line for line in logs)


def test_full_run_parallel_survives_single_launch_failure(tmp_path, monkeypatch):
    """某个目标 start_run 就抛异常：只把它记为 failed，其余目标照常跑完。"""
    cfg, store = make_env(tmp_path)
    monkeypatch.setattr(panel_sync, "PARALLEL_POLL_S", 0.005)
    instance_id = add_instance(store)
    target_ids = [add_panel_target(store, instance_id, f"m-{i}") for i in range(3)]

    FakeParallelEngine.instances.clear()
    install_fake_engine(monkeypatch,
                        lambda cfg_, store_: FakeParallelEngine(cfg_, store_,
                                                                delay=0.005, boom_at=2))
    report = run_full_run(cfg, store, FULL_CONF, parallel=2, log=lambda _m: None)

    engine = FakeParallelEngine.instances[-1]
    by_target = {item["target_id"]: item for item in report["ran"]}
    assert sorted(by_target) == sorted(target_ids)               # 每个目标都有汇总
    assert by_target[target_ids[1]]["status"] == "failed"
    assert by_target[target_ids[1]]["run_id"] is None
    assert by_target[target_ids[0]]["status"] == "done"
    assert by_target[target_ids[2]]["status"] == "done"
    assert len(engine.started) == 2                              # 只有 2 个真的启动了
    assert report["errors"] and "启动失败" in report["errors"][0]


def test_full_run_parallel_records_interrupt_on_ctrl_c(tmp_path, monkeypatch):
    """Ctrl-C：已启动未完成的 run 记为 interrupted，未启动的进 not_started，不向外抛。"""
    cfg, store = make_env(tmp_path)
    monkeypatch.setattr(panel_sync, "PARALLEL_POLL_S", 0.005)
    instance_id = add_instance(store)
    target_ids = [add_panel_target(store, instance_id, f"m-{i}") for i in range(3)]

    FakeParallelEngine.instances.clear()
    install_fake_engine(monkeypatch,
                        lambda cfg_, store_: FakeParallelEngine(
                            cfg_, store_, delay=5.0, fail_at=2))
    logs: list[str] = []
    report = run_full_run(cfg, store, FULL_CONF, parallel=2, log=logs.append)

    engine = FakeParallelEngine.instances[-1]
    assert report["interrupted"] is True
    assert engine.started == [target_ids[0]]                    # 第 2 次启动时"按了 Ctrl-C"
    assert [item["target_id"] for item in report["ran"]] == [target_ids[0]]
    assert report["ran"][0]["status"] == "interrupted"
    assert report["ran"][0]["overall_status"] is None
    assert report["not_started"] == [target_ids[1], target_ids[2]]
    assert report["errors"] == []
    assert any("中断" in line for line in logs)


# ============================================== db 关联（复用 deploy/link_panel_dbs）
def test_link_panel_databases_uses_real_deploy_link(tmp_path):
    """不 monkeypatch：真实 link() 从假 SQLite 判出种类，并写入实例 meta.db_path。"""
    cfg, store = make_env(tmp_path)
    db_path = make_fake_panel_db(tmp_path)
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path / "panels")]
    instance_id = add_instance(store, kind="one-api", base_url="http://127.0.0.1:3001")
    assert panel_sync._db_path_of(store.get_instance(instance_id)) == ""

    report = panel_sync.link_panel_databases(cfg, store, store.list_instances(),
                                            log=lambda _m: None)
    assert report["write"] is True
    assert report["linked"] == 1 and report["skipped"] == 0
    assert report["roots"] == [str(tmp_path / "panels")]
    assert panel_sync._db_path_of(store.get_instance(instance_id)) == str(db_path)

    again = panel_sync.link_panel_databases(cfg, store, store.list_instances(),
                                            log=lambda _m: None)
    assert again["linked"] == 0 and again["skipped"] == 1       # 幂等：已有 db_path
    assert "已有 db_path" in again["note"]


def test_sync_links_panel_db_before_reading_accounts(tmp_path, monkeypatch):
    """sync：读账号**之前**补齐 db_path，并汇报"db 关联：新关联 N 个（跳过 M）"。"""
    cfg, store = make_env(tmp_path)
    db_path = make_fake_panel_db(tmp_path)
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path / "panels")]
    instance_id = add_instance(store, kind="one-api", base_url="http://127.0.0.1:3001")
    install_fake_discovery(monkeypatch)                         # do_discover=True 但不真扫

    seen: list[dict] = []

    async def fake_fetch(instance: dict):
        seen.append(instance)
        return [copy.deepcopy(make_account(11, "https://api.deepseek.com"))], ""

    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch)
    config_path = write_config(tmp_path, [
        {"match": "api.deepseek.com", "models": ["m-1"], "panels": ["one-api"]}])
    conf, _ = load_conf(config_path)

    report = run_sync(cfg, store, conf, do_discover=True)
    assert report["db_link"]["write"] is True
    assert report["db_link"]["linked"] == 1 and report["db_link"]["skipped"] == 0
    assert panel_sync._db_path_of(store.get_instance(instance_id)) == str(db_path)
    assert seen and panel_sync._db_path_of(seen[0]) == str(db_path)  # 读账号时已带 db_path
    assert report["targets_created"] == 1

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("db 关联：新关联 1 个（跳过 0）" in line for line in logs)


def test_sync_db_link_reports_without_writing_on_dry_run(tmp_path, monkeypatch):
    """--dry-run（以及 --no-discover）：只报告"将关联"，db_path 绝不落库。"""
    cfg, store = make_env(tmp_path)
    make_fake_panel_db(tmp_path)
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path / "panels")]
    instance_id = add_instance(store, kind="one-api", base_url="http://127.0.0.1:3001")
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, "https://api.deepseek.com")]))
    config_path = write_config(tmp_path, [
        {"match": "api.deepseek.com", "models": ["m-1"], "panels": ["one-api"]}])
    conf, _ = load_conf(config_path)

    report = run_sync(cfg, store, conf, dry_run=True)           # run_sync 默认 no-discover
    assert report["db_link"]["write"] is False
    assert report["db_link"]["linked"] == 1                     # link 被调用：报告"将关联"
    assert report["db_link"]["writes_skipped"] == 1             # 但写被拦下
    assert panel_sync._db_path_of(store.get_instance(instance_id)) == ""

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("db 关联：将关联 1 个（跳过 0）" in line and "未写库" in line for line in logs)


def test_sync_db_link_failure_degrades_to_warning(tmp_path, monkeypatch):
    """link 抛异常：sync 不崩、记警告、其余流程照常（降级，不算 sync 错误）。"""
    cfg, store = make_env(tmp_path)
    cfg.data["discovery"]["extra_scan_roots"] = [str(tmp_path)]
    add_instance(store, kind="one-api", base_url="http://127.0.0.1:3001")
    install_fake_discovery(monkeypatch)
    linker = panel_sync.load_db_linker()

    def boom(*_args, **_kwargs):
        raise RuntimeError("db 炸了")

    monkeypatch.setattr(linker, "link", boom)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, "https://api.deepseek.com")]))
    config_path = write_config(tmp_path, [
        {"match": "api.deepseek.com", "models": ["m-1"], "panels": ["one-api"]}])
    conf, _ = load_conf(config_path)

    logs: list[str] = []
    report = run_sync(cfg, store, conf, do_discover=True, log=logs.append)
    assert report["ok"] is True and report["errors"] == []
    assert report["db_link"]["errors"] and "RuntimeError" in report["db_link"]["errors"][0]
    assert report["targets_created"] == 1                       # 其余流程照常
    assert any("[警告]" in line and "面板库关联失败" in line for line in logs)


def test_db_scan_roots_precedence_and_cli_override(tmp_path, monkeypatch):
    """扫描根：--db-root > config.discovery.extra_scan_roots > /panels。"""
    cfg, store = make_env(tmp_path)
    assert panel_sync.db_scan_roots(cfg) == ["/panels"]                  # 内置缺省
    cfg.data["discovery"]["extra_scan_roots"] = ["/data/panels"]
    assert panel_sync.db_scan_roots(cfg) == ["/data/panels"]             # 配置
    assert panel_sync.db_scan_roots(cfg, ["/x", "/y"]) == ["/x", "/y"]   # CLI 覆盖

    add_instance(store, kind="one-api", base_url="http://127.0.0.1:3001")
    roots_seen: list[list[str]] = []

    def fake_link(link_store, roots, log=print):
        roots_seen.append(list(roots))
        return {"links": [], "skipped": []}

    monkeypatch.setattr(panel_sync.load_db_linker(), "link", fake_link)
    report = panel_sync.link_panel_databases(cfg, store, store.list_instances(),
                                            roots=["/cli/root"], log=lambda _m: None)
    assert roots_seen == [["/cli/root"]]
    assert report["roots"] == ["/cli/root"]


def test_db_link_not_scanned_when_all_instances_linked(tmp_path, monkeypatch):
    """参与实例都已有 db_path → 不扫描、不调用 link()（避免每轮白扫文件系统）。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="one-api", base_url="http://127.0.0.1:3001",
                 db_path="/panels/one-api/one-api.db")
    calls: list = []
    monkeypatch.setattr(panel_sync.load_db_linker(), "link",
                        lambda *args, **kwargs: (calls.append(args), {})[1])
    report = panel_sync.link_panel_databases(cfg, store, store.list_instances(),
                                            log=lambda _m: None)
    assert calls == []
    assert report["linked"] == 0 and report["skipped"] == 1
    assert "已有 db_path" in report["note"]


def test_cli_parallel_and_db_root_flags(tmp_path, monkeypatch, capsys):
    """main()：--parallel / --db-root 接受并接线（dry-run 全链路，不写库）。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, PANEL_URL)]))
    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["m-1"]}])

    code = panel_sync.main(["--config", str(config_path), "--no-discover", "--dry-run",
                            "--json", "--full-run", "--parallel", "3",
                            "--db-root", str(tmp_path)])
    out = capsys.readouterr().out
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "{")
    end = max(i for i, line in enumerate(lines) if line.strip() == "}")
    payload = json.loads("\n".join(lines[start:end + 1]))

    assert code == 0
    assert payload["sync"]["db_link"]["write"] is False
    assert payload["sync"]["db_link"]["roots"] == [str(tmp_path)]
    assert payload["full_run"]["parallel"] == 3
    assert store.list_targets(enabled_only=False) == []         # dry-run 没写库


# ============================================================================
# 新语义（v2）：仅 ApiKey 账号 / 全部模型 / 默认不启用 / 筛选 / 调度只含启用目标
# ============================================================================
def json_payload(capsys) -> dict:
    """从 main() 的 stdout 里取出 JSON 对象（日志与 JSON 混排）。"""
    out = capsys.readouterr().out
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "{")
    end = max(i for i, line in enumerate(lines) if line.strip() == "}")
    return json.loads("\n".join(lines[start:end + 1]))


# ---------------------------------------------------------- A. 仅 apikey 账号
@pytest.mark.parametrize("account,kind,expected", [
    ({"type": "apikey"}, "sub2api", True),
    ({"type": "api_key"}, "sub2api", True),
    ({"type": "api-key"}, "sub2api", True),
    ({"type": "API Key"}, "sub2api", True),
    ({"type": "oauth"}, "sub2api", False),
    ({"type": "setup-token"}, "sub2api", False),
    ({"type": "upstream"}, "sub2api", False),
    ({"type": "bedrock"}, "sub2api", False),
    ({"type": "service_account"}, "sub2api", False),
    # new-api/one-api 数字型渠道：有 api_key 才算 API Key 账号
    ({"type": 1, "credentials": {"api_key": "sk-x"}}, "new-api", True),
    ({"type": "1", "credentials": {"api_key": "sk-x"}}, "new-api", True),
    ({"type": "1", "api_key": "sk-x"}, "one-api", True),
    ({"type": 1, "key": "sk-x"}, "one-api", True),
    ({"type": 1}, "new-api", False),
    ({"type": "1", "credentials": {}}, "new-api", False),
    # 字符串型 type 优先于凭据：type=oauth 即使带 api_key 也不算 API Key
    ({"type": "oauth", "credentials": {"api_key": "sk-x"}}, "sub2api", False),
    ({"credentials": {"type": "oauth", "api_key": "sk-x"}}, "sub2api", False),
    ({"credentials": {"account_type": "apikey", "api_key": "sk-x"}}, "sub2api", True),
])
def test_account_is_apikey_shapes(account, kind, expected):
    """字符串型 type 按名字判定；数字型渠道按凭据有无判定。"""
    assert panel_sync.account_is_apikey(account, kind) is expected


def test_account_type_check_reason_is_human_readable():
    """判定依据（--dump-accounts / 跳过明细用）含类型值与 eligible 结论。"""
    ok, why = panel_sync.account_type_check({"type": "apikey"}, "sub2api")
    assert ok and "type=apikey" in why and "eligible=yes" in why
    ok, why = panel_sync.account_type_check({"type": "oauth"}, "sub2api")
    assert not ok and "type=oauth" in why and "eligible=no" in why
    ok, why = panel_sync.account_type_check(
        {"type": "1", "credentials": {"api_key": "sk-x"}}, "new-api")
    assert ok and "credentials.api_key" in why and "eligible=yes" in why


def test_normalize_account_type_aliases():
    assert panel_sync.normalize_account_type("api_key") == "apikey"
    assert panel_sync.normalize_account_type("API-KEY") == "apikey"
    assert panel_sync.normalize_account_type("setup_token") == "setup-token"
    assert panel_sync.normalize_account_type("OAuth") == "oauth"
    assert panel_sync.normalize_account_type("") == ""


# ------------------------------------------------------------ B. 所有模型
def test_account_models_shapes_and_dedup_order():
    """new-api 逗号串/列表；sub2api model_mapping 键值并集 + extra 清单；去重保序。"""
    assert panel_sync.account_models({"models": "m-1, m-2"}, "new-api") == ["m-1", "m-2"]
    assert panel_sync.account_models({"models": ["m-1", "m-2"]}, "one-api") == \
        ["m-1", "m-2"]
    mapping = {"claude-sonnet-4": "deepseek-v4.1-flash", "b": "claude-sonnet-4"}
    account = {"credentials": {"model_mapping": json.dumps(mapping)},
               "extra": {"models": ["extra-1"],
                         "available_models": ["extra-1", "extra-2"]}}
    assert panel_sync.account_models(account, "sub2api") == [
        "claude-sonnet-4", "deepseek-v4.1-flash", "b", "extra-1", "extra-2"]
    # new-api 以渠道 models 列为准（DB 里的 model_mapping 列不摊开）
    assert panel_sync.account_models(
        {"models": ["m-1"], "extra": {"model_mapping": '{"gpt-4o": "m-9"}'}},
        "new-api") == ["m-1"]
    assert panel_sync.account_models({"type": "apikey"}, "sub2api") == []


def test_sub2api_model_mapping_creates_all_models_pending(tmp_path, monkeypatch):
    """sub2api：model_mapping（字符串 JSON）键值并集 → 全部模型建目标且默认不启用。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="sub2api")
    mapping = {"claude-sonnet-4": "deepseek-v4.1-flash",
               "gpt-4o": "deepseek-v4.1-flash-1017",
               "o3-mini": "kimi-k2"}
    account = make_account(71, "mapping-pool")
    account["credentials"] = {"api_key": UPSTREAM_KEY, "base_url": UPSTREAM_URL,
                              "model_mapping": json.dumps(mapping, ensure_ascii=False)}
    account["extra"] = {"models": ["extra-model"]}
    expected = ["claude-sonnet-4", "deepseek-v4.1-flash", "gpt-4o",
                "deepseek-v4.1-flash-1017", "o3-mini", "kimi-k2", "extra-model"]
    assert panel_sync.account_models(account, "sub2api") == expected
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([account]))

    config_path = write_config(tmp_path, [{"match": "mapping-pool"}])  # 无 models → 不预启用
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    targets = store.list_targets(enabled_only=False)
    assert sorted(t["model"] for t in targets) == sorted(expected)
    assert all(t["enabled"] == 0 for t in targets)                   # 默认不启用
    assert report["models_total"] == 7
    assert report["targets_created"] == 7
    assert report["targets_created_enabled"] == 0
    assert report["targets_created_pending"] == 7
    assert report["targets_pending"] == 7
    assert store.list_schedules() == []                              # 无启用目标 → 无调度


def test_newapi_numeric_channel_needs_key_and_comma_models(tmp_path, monkeypatch):
    """new-api/one-api：取到 api_key 才算 ApiKey 账号；models 逗号串可解析。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="new-api", base_url="http://127.0.0.1:3000")
    keyed = {"id": 61, "name": "chan-key", "type": "1", "status": "1",
             "platform": "deepseek", "base_url": UPSTREAM_URL,
             "credentials": {"api_key": UPSTREAM_KEY, "base_url": UPSTREAM_URL},
             "models": "m-1,m-2"}
    no_key = {"id": 62, "name": "chan-no-key", "type": "1", "status": "1",
              "platform": "deepseek", "base_url": UPSTREAM_URL,
              "credentials": {}, "models": "m-1"}
    assert panel_sync.account_models(keyed, "new-api") == ["m-1", "m-2"]
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([keyed, no_key]))

    config_path = write_config(tmp_path, [
        {"match": "chan-key", "models": ["m-2"]},
        {"match": "chan-no-key", "models": ["*"]},
    ])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    rows = {t["model"]: t["enabled"] for t in store.list_targets(enabled_only=False)}
    assert rows == {"m-1": 0, "m-2": 1}          # 名单只点名 m-2 → m-1 待人工确认
    assert report["accounts_apikey"] == 1 and report["accounts_total"] == 2
    assert report["skip_histogram"][panel_sync.SKIP_ACCOUNT_TYPE] == 1
    detail = next(s["detail"] for s in report["skipped"]
                  if s["reason"] == panel_sync.SKIP_ACCOUNT_TYPE)
    assert "未取到 api_key" in detail


def test_non_apikey_account_gets_no_target_even_if_seeded(tmp_path, monkeypatch):
    """非 apikey（如 oauth）账号：即使被名单点名也不建目标，只记跳过原因。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="sub2api")
    oauth = make_account(51, "oauth-pool", models=["m-1"], type="oauth",
                         credentials={"api_key": "sk-oauth-should-not-count",
                                      "base_url": UPSTREAM_URL})
    apikey = make_account(52, "apikey-pool", models=["m-1"])
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([oauth, apikey]))

    config_path = write_config(tmp_path, [
        {"match": "oauth-pool", "models": ["*"]},
        {"match": "apikey-pool", "models": ["*"]},
    ])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 1
    assert panel_sync._as_dict(targets[0]["extra"])["account_id"] == "52"
    assert targets[0]["enabled"] == 1
    assert report["accounts_total"] == 2 and report["accounts_apikey"] == 1
    assert report["skip_histogram"][panel_sync.SKIP_ACCOUNT_TYPE] == 1
    skipped = [s for s in report["skipped"]
               if s["reason"] == panel_sync.SKIP_ACCOUNT_TYPE]
    assert skipped and "type=oauth" in skipped[0]["detail"]
    assert "eligible=no" in skipped[0]["detail"]

    logs: list[str] = []
    run_sync(cfg, store, conf, dump_accounts=True, log=logs.append)
    assert any("类型判定：type=oauth eligible=no" in line for line in logs)
    assert any("类型判定：type=apikey eligible=yes" in line for line in logs)

    dump = panel_sync.sanitize_account_for_dump(oauth)
    assert dump["credentials"]["api_key"] != "sk-oauth-should-not-count"  # 凭据脱敏


def test_account_types_relaxable_via_config_and_cli(tmp_path, monkeypatch):
    """defaults.account_types 放宽到 oauth 后也建目标；--account-type 覆盖配置。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="sub2api")
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(101, "oauth-pool", models=["m-1"],
                                                 type="oauth")]))
    config_path = write_config(
        tmp_path, [{"match": "oauth-pool"}],
        defaults={"panels": ["sub2api"], "suite_patrol": ["consistency"],
                  "interval_minutes": 30, "protocol": "openai_chat",
                  "account_types": ["apikey", "oauth"]})
    conf, _ = load_conf(config_path)

    report = run_sync(cfg, store, conf)
    targets = store.list_targets(enabled_only=False)
    assert len(targets) == 1 and targets[0]["enabled"] == 0
    assert panel_sync._as_dict(targets[0]["extra"])["account_type"] == "oauth"
    assert report["account_types"] == ["apikey", "oauth"]
    assert report["accounts_type_eligible"] == 1

    report = run_sync(cfg, store, conf, filter_account_types=["apikey"])   # CLI 覆盖
    assert report["account_types"] == ["apikey"]
    assert report["accounts_type_eligible"] == 0
    assert report["skip_histogram"][panel_sync.SKIP_ACCOUNT_TYPE] == 1


# ------------------------------------------------- C. 默认不启用 + 预启用名单
def test_seed_allowlist_wildcard_and_explicit_models(tmp_path, monkeypatch):
    """预启用名单：models: ["*"] 启用该账号全部；列名只启用命中的模型。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([
        make_account(71, "wild-pool", models=["m-a", "m-b"]),
        make_account(72, "partial-pool", models=["m-a", "m-b"]),
    ]))
    config_path = write_config(tmp_path, [
        {"match": "wild-pool", "models": ["*"]},
        {"match": "partial-pool", "models": ["m-b"]},
    ])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    rows = {(panel_sync._as_dict(t["extra"])["account_id"], t["model"]): t["enabled"]
            for t in store.list_targets(enabled_only=False)}
    assert rows == {("71", "m-a"): 1, ("71", "m-b"): 1,
                    ("72", "m-a"): 0, ("72", "m-b"): 1}
    assert report["models_total"] == 4
    assert report["targets_created_enabled"] == 3
    assert report["targets_created_pending"] == 1
    assert report["targets_pending"] == 1
    enabled = {t["id"] for t in store.list_targets(enabled_only=True)}
    assert set(store.list_schedules()[0]["target_ids"]) == enabled


def test_report_lines_include_new_summary_fields(tmp_path, monkeypatch):
    """汇报文本含：仅 ApiKey 账号 X/Y、模型总数、新建(启用/待确认)、待人工确认。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    first_accounts = [make_account(81, "seed-pool", models=["m-a", "m-b"]),
                      make_account(82, "idle-pool", models=["m-a"])]
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch(first_accounts))
    config_path = write_config(tmp_path, [{"match": "seed-pool", "models": ["*"]}])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("仅 ApiKey 账号 2/2 个" in line for line in logs)
    assert any("模型总数 3 个" in line for line in logs)
    assert any("新建 3（启用 2 / 待确认 1）" in line for line in logs)
    assert any("待人工确认（disabled）1 个" in line for line in logs)

    # dry-run：新增一个命中名单的账号 → 预测调度会更新（新目标作为占位计入）
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch(
        first_accounts + [make_account(83, "seed-pool-2", models=["m-c"])]))
    dry = run_sync(cfg, store, conf, dry_run=True)
    assert dry["targets_created"] == 1 and dry["targets_created_enabled"] == 1
    assert dry["schedule"]["target_count"] == 3
    assert dry["schedule"]["changed"] is True
    assert "dry-run" in dry["schedule"]["note"]
    assert store.list_schedules()[0]["target_ids"] == [1, 2]   # dry-run 未写库


def test_existing_target_extra_backfilled_without_touching_enabled(tmp_path, monkeypatch):
    """旧目标回填 account_type/account_name；enabled 保持不变（启用/停用都不动）。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([
        make_account(11, PANEL_URL, models=["m-1"]),
        make_account(12, "other-pool", models=["m-1"]),
    ]))
    old_enabled = store.add_target(instance_id=instance_id, name="old-target",
                                   protocol="openai_chat", base_url=UPSTREAM_URL,
                                   api_key=UPSTREAM_KEY, model="m-1", enabled=1,
                                   extra={"source": panel_sync.TARGET_SOURCE,
                                          "account_id": "11", "model": "m-1"})
    old_idle = store.add_target(instance_id=instance_id, name="old-idle",
                                protocol="openai_chat", base_url=UPSTREAM_URL,
                                api_key=UPSTREAM_KEY, model="m-1", enabled=0,
                                extra={"source": panel_sync.TARGET_SOURCE,
                                       "account_id": "12", "model": "m-1"})
    config_path = write_config(tmp_path, [{"match": PANEL_URL, "models": ["*"]}])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    target = store.get_target(old_enabled)
    extra = panel_sync._as_dict(target["extra"])
    assert extra["account_type"] == "apikey"
    assert extra["account_name"] == PANEL_URL
    assert target["enabled"] == 1                         # 回填不动 enabled
    idle = store.get_target(old_idle)
    assert panel_sync._as_dict(idle["extra"])["account_name"] == "other-pool"
    assert idle["enabled"] == 0                           # 停用状态同样不动
    assert report["targets_created"] == 0
    assert report["targets_reused"] == 2
    assert report["targets_reused_enabled"] == 1
    assert report["targets_reused_disabled"] == 1
    fields = next(u["fields"] for u in report["updated"] if u["target_id"] == old_enabled)
    assert "extra" in fields


# --------------------------------------------------------------- D. 筛选
def test_select_targets_filters_scope(tmp_path):
    """select_targets：instance/account-type/account 组合筛选；启停只动 panel_sync。"""
    cfg, store = make_env(tmp_path)
    sub2 = add_instance(store, kind="sub2api", base_url="https://sub.example")
    newapi = add_instance(store, kind="new-api", base_url="http://127.0.0.1:3000")

    def add(instance_id, account_id, account_name, account_type, model, enabled, source):
        return store.add_target(instance_id=instance_id, name=f"{account_name}:{model}",
                                protocol="openai_chat", base_url=UPSTREAM_URL,
                                api_key=UPSTREAM_KEY, model=model, enabled=enabled,
                                extra={"source": source, "account_id": account_id,
                                       "account_name": account_name,
                                       "account_type": account_type, "model": model})

    t_sub = add(sub2, "11", "yyt-pool", "apikey", "m-1", True, panel_sync.TARGET_SOURCE)
    t_new = add(newapi, "21", "chan-1", "apikey", "m-9", False, panel_sync.TARGET_SOURCE)
    t_oauth = add(sub2, "31", "oauth-pool", "oauth", "m-2", False,
                  panel_sync.TARGET_SOURCE)
    t_manual = add(sub2, "41", "manual", "apikey", "m-3", True, "manual")

    def ids(targets):
        return [int(t["id"]) for t in targets]

    assert ids(panel_sync.select_targets(store)) == [t_sub, t_new, t_oauth]
    assert ids(panel_sync.select_targets(store, instances=["new-api"])) == [t_new]
    assert ids(panel_sync.select_targets(store, instances=[str(sub2)])) == [t_sub, t_oauth]
    assert ids(panel_sync.select_targets(store, account_types=["oauth"])) == [t_oauth]
    assert ids(panel_sync.select_targets(store, accounts=["yyt"])) == [t_sub]
    assert ids(panel_sync.select_targets(store, accounts=["41"], source=None)) == [t_manual]
    assert ids(panel_sync.select_targets(store, source=None)) == \
        [t_sub, t_new, t_oauth, t_manual]

    dry = panel_sync.set_targets_enabled(store, False, dry_run=True)
    assert dry["matched"] == 3 and dry["disabled"] == 1    # 只有 t_sub 当前启用
    assert store.get_target(t_sub)["enabled"] == 1         # dry-run 没写库
    op = panel_sync.set_targets_enabled(store, False)
    assert op["disabled_ids"] == [t_sub]
    assert store.get_target(t_sub)["enabled"] == 0
    assert store.get_target(t_manual)["enabled"] == 1      # 手工目标不动


def test_cli_filters_scope_sync_list_enable_disable(tmp_path, monkeypatch, capsys):
    """--instance/--account-type/--account 作用于 sync、--list、--enable/--disable。"""
    cfg, store = make_env(tmp_path)
    add_instance(store, kind="sub2api", base_url="https://sub.example")
    add_instance(store, kind="new-api", base_url="http://127.0.0.1:3000")
    newapi_account = {"id": 21, "name": "chan-1", "type": "1", "status": "1",
                      "platform": "deepseek", "base_url": UPSTREAM_URL,
                      "credentials": {"api_key": UPSTREAM_KEY,
                                      "base_url": UPSTREAM_URL},
                      "models": "m-9"}

    async def fetch(instance):
        if "sub2api" in str(instance.get("kind") or ""):
            return [copy.deepcopy(make_account(11, "yyt-pool", models=["m-1", "m-2"]))], ""
        return [copy.deepcopy(newapi_account)], ""

    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fetch)
    config_path = write_config(tmp_path, [
        {"match": "yyt-pool", "models": ["*"]},
        {"match": "chan-1", "models": ["*"]},
    ])
    base = ["--config", str(config_path), "--no-discover", "--json"]

    # 1) sync 只处理 --instance new-api（dry-run 不写库）
    code = panel_sync.main(base + ["--dry-run", "--instance", "new-api"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["instances_selected"] == 1
    assert payload["sync"]["instances_cli_filtered"] == 1
    assert payload["sync"]["targets_created"] == 1
    assert store.list_targets(enabled_only=False) == []

    # 2) 真实 sync：两个实例共 3 个目标（sub2api 2 + new-api 1）且全部启用
    code = panel_sync.main(base)
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["targets_created"] == 3
    assert payload["sync"]["accounts_apikey"] == 2
    rows = {(panel_sync._as_dict(t["extra"])["account_id"], t["model"]): t
            for t in store.list_targets(enabled_only=False)}
    assert set(rows) == {("11", "m-1"), ("11", "m-2"), ("21", "m-9")}
    assert all(t["enabled"] == 1 for t in rows.values())
    all_ids = sorted(t["id"] for t in rows.values())
    assert sorted(store.list_schedules()[0]["target_ids"]) == all_ids

    # 3) --list --instance sub2api：只列该实例目标
    code = panel_sync.main(base + ["--list", "--instance", "sub2api"])
    payload = json_payload(capsys)
    assert code == 0
    assert sorted(item["model"] for item in payload["listed"]) == ["m-1", "m-2"]
    assert all(item["instance_kind"] == "sub2api" for item in payload["listed"])
    assert all(item["account_type"] == "apikey" for item in payload["listed"])
    assert all(item["source"] == "panel_sync" for item in payload["listed"])

    # 4) --account + --disable --dry-run：只报告（含调度预测）
    code = panel_sync.main(base + ["--disable", "--account", "yyt", "--dry-run"])
    payload = json_payload(capsys)
    assert payload["disable"]["disabled"] == 2
    assert payload["schedule_refresh"]["target_count"] == 1   # 预测只剩 new-api 目标
    assert all(t["enabled"] == 1 for t in store.list_targets(enabled_only=False))

    # 5) 真停用 sub2api 的 2 个目标 → 调度只剩 new-api 目标
    code = panel_sync.main(base + ["--disable", "--account", "yyt"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["disable"]["disabled"] == 2
    assert payload["disable"]["targets_pending_after"] == 2
    assert payload["sync"]["targets_pending"] == 2
    assert store.list_schedules()[0]["target_ids"] == [rows[("21", "m-9")]["id"]]

    # 6) --enable --instance sub2api：恢复；调度回到 3 个目标
    code = panel_sync.main(base + ["--enable", "--instance", "sub2api"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["enable"]["enabled"] == 2
    assert sorted(store.list_schedules()[0]["target_ids"]) == all_ids

    # 7) --account-type / --account 也作用于 --list
    code = panel_sync.main(base + ["--list", "--account-type", "oauth"])
    assert json_payload(capsys)["listed"] == []
    code = panel_sync.main(base + ["--list", "--account-type", "apikey",
                                   "--account", "yyt"])
    payload = json_payload(capsys)
    assert code == 0
    assert sorted(item["model"] for item in payload["listed"]) == ["m-1", "m-2"]


def test_cli_apply_allowlist_recomputes_enabled(tmp_path, monkeypatch, capsys):
    """--apply-allowlist：命中的启用、未命中的停用（sync 本身不覆盖 enabled）。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([
        make_account(81, "seed-pool", models=["m-a"]),
        make_account(82, "other-pool", models=["m-a"]),
    ]))
    config_path = write_config(tmp_path, [{"match": "seed-pool", "models": ["*"]}])
    base = ["--config", str(config_path), "--no-discover", "--json"]

    code = panel_sync.main(base)
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["targets_created_enabled"] == 1
    rows = {panel_sync._as_dict(t["extra"])["account_id"]: t
            for t in store.list_targets(enabled_only=False)}
    assert rows["81"]["enabled"] == 1 and rows["82"]["enabled"] == 0

    # 配置改成只点名 other-pool：sync 不动；--apply-allowlist 才重算
    config_path = write_config(tmp_path, [{"match": "other-pool", "models": ["*"]}])
    base = ["--config", str(config_path), "--no-discover", "--json"]
    panel_sync.main(base)
    capsys.readouterr()
    assert store.get_target(rows["81"]["id"])["enabled"] == 1     # sync 没覆盖
    code = panel_sync.main(base + ["--apply-allowlist"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["apply_allowlist"]["enabled"] == 1
    assert payload["sync"]["apply_allowlist"]["disabled"] == 1
    assert store.get_target(rows["81"]["id"])["enabled"] == 0
    assert store.get_target(rows["82"]["id"])["enabled"] == 1


# ------------------------------------- 调度：只含 enabled 目标（协调者要求）
def test_schedule_contains_only_enabled_panel_targets(tmp_path, monkeypatch):
    """调度 target_ids = 当前 enabled 的 panel_sync 目标；disabled 目标绝不入调度。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([
        make_account(81, "seed-pool", models=["m-a", "m-b"]),
        make_account(82, "idle-pool", models=["m-a"]),
    ]))
    config_path = write_config(tmp_path, [{"match": "seed-pool", "models": ["m-a"]}])
    conf, _ = load_conf(config_path)
    report = run_sync(cfg, store, conf)

    rows = {(panel_sync._as_dict(t["extra"])["account_id"], t["model"]): t
            for t in store.list_targets(enabled_only=False)}
    assert rows[("81", "m-a")]["enabled"] == 1
    assert rows[("81", "m-b")]["enabled"] == 0
    assert rows[("82", "m-a")]["enabled"] == 0
    schedule = store.list_schedules()[0]
    assert schedule["enabled"] == 1
    assert schedule["target_ids"] == [rows[("81", "m-a")]["id"]]
    assert report["targets_pending"] == 2
    assert panel_sync.enabled_panel_target_ids(store) == [rows[("81", "m-a")]["id"]]


def test_enabled_target_joins_schedule_on_next_sync(tmp_path, monkeypatch):
    """人工 --enable 之后，下一轮 sync 把目标纳入调度（sync 仍不覆盖 enabled）。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([
        make_account(81, "seed-pool", models=["m-a"]),
        make_account(82, "idle-pool", models=["m-a"]),
    ]))
    config_path = write_config(tmp_path, [{"match": "seed-pool", "models": ["*"]}])
    conf, _ = load_conf(config_path)
    run_sync(cfg, store, conf)

    rows = {panel_sync._as_dict(t["extra"])["account_id"]: t
            for t in store.list_targets(enabled_only=False)}
    idle_id = rows["82"]["id"]
    assert store.list_schedules()[0]["target_ids"] == [rows["81"]["id"]]

    op = panel_sync.set_targets_enabled(store, True, accounts=["idle-pool"])
    assert op["enabled_ids"] == [idle_id]
    assert op["targets_pending_after"] == 0

    report = run_sync(cfg, store, conf)                    # 下一轮 sync：未被名单点名也不改回来
    assert report["targets_reused"] == 2
    assert store.get_target(idle_id)["enabled"] == 1
    schedule = store.list_schedules()[0]
    assert sorted(schedule["target_ids"]) == sorted([rows["81"]["id"], idle_id])
    assert schedule["enabled"] == 1


def test_no_enabled_targets_pauses_schedule_and_no_run(tmp_path, monkeypatch):
    """全部 disabled：不创建/暂停调度、清空 target_ids，全量检测不会触发运行。"""
    cfg, store = make_env(tmp_path)
    add_instance(store)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(91, "idle-pool", models=["m-a"])]))
    config_path = write_config(tmp_path,
                               [{"match": "idle-pool", "models": ["not-seeded"]}])
    conf, _ = load_conf(config_path)

    report = run_sync(cfg, store, conf)
    target = store.list_targets(enabled_only=False)[0]
    assert target["enabled"] == 0
    assert report["targets_created_pending"] == 1
    assert any("当前无启用目标，巡检已暂停" in note for note in report["notes"])
    assert store.list_schedules() == []                    # 无启用目标 → 不创建调度

    # 已有历史调度（例如之前有人启用过）→ 本轮被暂停并清空 target_ids
    schedule_id = store.add_schedule([target["id"]], ["panel_sync", "consistency"], 30)
    assert store.list_schedules()[0]["enabled"] == 1
    run_sync(cfg, store, conf)
    schedule = store.list_schedules()[0]
    assert schedule["id"] == schedule_id and schedule["enabled"] == 0
    assert schedule["target_ids"] == []

    # 调度停用 + 目标 disabled → 全量检测不会启动任何 run
    full = asyncio.run(panel_sync.full_run(cfg, store, FULL_CONF, dry_run=True,
                                           log=lambda _m: None))
    assert full["targets"] == 0 and full["would_run"] == []
    assert store.list_runs(limit=10) == []


def test_cli_ops_work_without_config_gate(tmp_path, monkeypatch, capsys):
    """配置缺失/为空时 sync 不动，但 --list/--enable/--disable 仍作用于库中目标。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = store.add_target(instance_id=instance_id, name="t",
                                 protocol="openai_chat", base_url=UPSTREAM_URL,
                                 api_key=UPSTREAM_KEY, model="m-1", enabled=False,
                                 extra={"source": panel_sync.TARGET_SOURCE,
                                        "account_id": "11", "account_name": "yyt-pool",
                                        "account_type": "apikey", "model": "m-1"})
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    calls: list = []
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([], calls))
    missing = tmp_path / "nope.yaml"

    code = panel_sync.main(["--config", str(missing), "--no-discover", "--json", "--list"])
    payload = json_payload(capsys)
    assert code == 0
    assert [item["target_id"] for item in payload["listed"]] == [target_id]
    assert payload["sync"]["targets_created"] == 0
    assert calls == []                                    # 配置缺失：连面板都没读

    code = panel_sync.main(["--config", str(missing), "--no-discover", "--json", "--enable"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["enable"]["enabled"] == 1
    assert store.get_target(target_id)["enabled"] == 1

    code = panel_sync.main(["--config", str(missing), "--no-discover", "--json",
                            "--disable", "--account", "yyt"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["disable"]["disabled"] == 1
    assert store.get_target(target_id)["enabled"] == 0


# ============================================================================
# 僵尸 run 清理（进程/容器重启后遗留的 queued/running）
# ============================================================================
def add_stale_run(store: Store, target_id: int, suite: list[str], *,
                  age_seconds: float, status: str = "running") -> int:
    """建一个 ``created_at`` 已回拨 ``age_seconds`` 的 run（模拟重启前的残留）。"""
    run_id = store.create_run(target_id, list(suite), {})
    fields: dict = {"status": status}
    if status == "running":
        fields["started_at"] = time.time() - age_seconds
    if status == "done":
        fields["finished_at"] = time.time() - age_seconds
    store.update_run(run_id, **fields)
    store.execute("UPDATE runs SET created_at=? WHERE id=?",
                  (time.time() - age_seconds, run_id))
    return run_id


def stale_conf(tmp_path: pathlib.Path, **defaults_overrides) -> dict:
    defaults = {"panels": ["sub2api"], "suite_full": ["fingerprint", "identity"],
                "suite_patrol": ["consistency"], "interval_minutes": 30,
                "protocol": "openai_chat"}
    defaults.update(defaults_overrides)
    path = write_config(tmp_path, [], defaults=defaults)
    conf, reason = load_conf(path)
    assert reason == ""
    return conf


def test_effective_stale_run_minutes_resolution():
    """阈值解析：CLI > 配置 > 90；非法回缺省、负值按 0（禁用）。"""
    assert panel_sync.DEFAULT_STALE_RUN_MINUTES == 90
    assert panel_sync.effective_stale_run_minutes({}) == 90
    assert panel_sync.effective_stale_run_minutes({"stale_run_minutes": 15}) == 15
    assert panel_sync.effective_stale_run_minutes({"stale_run_minutes": "15"}) == 15
    assert panel_sync.effective_stale_run_minutes({"stale_run_minutes": 0}) == 0
    assert panel_sync.effective_stale_run_minutes({"stale_run_minutes": -5}) == 0
    assert panel_sync.effective_stale_run_minutes({"stale_run_minutes": "oops"}) == 90
    assert panel_sync.effective_stale_run_minutes({"stale_run_minutes": 15}, 45) == 45
    assert panel_sync.effective_stale_run_minutes({}, 0) == 0


def test_sync_cleans_stale_runs_but_keeps_young_and_finished(tmp_path, monkeypatch):
    """超阈值的 queued/running 置 failed；年轻 running 与历史 done 不动；证据保留。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)
    suite = ["fingerprint", "identity"]

    stale_running = add_stale_run(store, target_id, suite, age_seconds=3 * 3600)
    stale_queued = add_stale_run(store, target_id, suite, age_seconds=2 * 3600,
                                 status="queued")
    young_running = add_stale_run(store, target_id, suite, age_seconds=60)
    old_done = add_stale_run(store, target_id, suite, age_seconds=5 * 3600,
                             status="done")
    # 证据：清理只动 runs 行，results/findings/probe_records 必须还在。
    store.add_result(stale_running, "identity", "身份一致性", "pass", 90.0, 0.9,
                     "ok", {}, 12, 1, 2)
    store.add_finding(stale_running, target_id, instance_id, "identity", "warn",
                      "cat", "标题", "细节", {})
    store.add_probe_record(run_id=stale_running, target_id=target_id, probe_id="p1",
                           protocol="openai_chat", model="m-1", ok=True)

    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([]))
    report = run_sync(cfg, store, stale_conf(tmp_path))

    assert report["stale_runs"]["threshold_minutes"] == 90
    assert report["stale_runs"]["disabled"] is False
    assert report["stale_runs"]["matched"] == 2
    assert report["stale_runs"]["cleaned"] == 2
    assert report["stale_runs"]["ids"] == [stale_running, stale_queued]

    for run_id in (stale_running, stale_queued):
        row = store.get_run(run_id)
        assert row["status"] == "failed"
        assert row["error"] == panel_sync.STALE_RUN_ERROR
        assert row["finished_at"] is not None and row["finished_at"] >= 0
    young = store.get_run(young_running)
    assert young["status"] == "running"
    assert young["finished_at"] is None and young["error"] is None
    done = store.get_run(old_done)
    assert done["status"] == "done" and done["error"] is None

    assert len(store.list_results(stale_running)) == 1
    assert len(store.list_findings(run_id=stale_running)) == 1
    assert len(store.list_probe_records(stale_running)) == 1

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any(line.endswith("僵尸运行清理：2 个（阈值 90 分钟）") for line in logs)
    assert any("僵尸运行清理" in note for note in report["notes"])


def test_stale_cleanup_disabled_by_flag_or_zero_threshold(tmp_path, monkeypatch):
    """--no-cleanup-stale / --stale-run-minutes 0：都不清理，run 保持原状态。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)
    suite = ["fingerprint", "identity"]
    run_id = add_stale_run(store, target_id, suite, age_seconds=3 * 3600)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([]))
    conf = stale_conf(tmp_path)

    report = run_sync(cfg, store, conf, cleanup_stale=False)
    assert report["stale_runs"]["disabled"] is True
    assert report["stale_runs"]["cleaned"] == 0
    assert store.get_run(run_id)["status"] == "running"

    report = run_sync(cfg, store, conf, stale_run_minutes=0)
    assert report["stale_runs"]["disabled"] is True
    assert report["stale_runs"]["threshold_minutes"] == 0
    assert store.get_run(run_id)["status"] == "running"

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("僵尸运行清理：已禁用" in line for line in logs)


def test_stale_cleanup_dry_run_reports_without_writing(tmp_path, monkeypatch):
    """--dry-run：只报告"将清理 N 个"（匹配数），绝不写库。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)
    suite = ["fingerprint", "identity"]
    run_id = add_stale_run(store, target_id, suite, age_seconds=3 * 3600)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([]))
    conf = stale_conf(tmp_path)

    report = run_sync(cfg, store, conf, dry_run=True)
    assert report["stale_runs"]["dry_run"] is True
    assert report["stale_runs"]["matched"] == 1
    assert report["stale_runs"]["ids"] == [run_id]
    assert report["stale_runs"]["cleaned"] == 0
    row = store.get_run(run_id)
    assert row["status"] == "running"                     # dry-run 未写库
    assert row["finished_at"] is None and row["error"] is None

    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    assert any("[dry-run] 僵尸运行清理：将清理 1 个（阈值 90 分钟）" in line
               for line in logs)


def test_stale_cleanup_unblocks_full_run_idempotency(tmp_path, monkeypatch):
    """清理后 find_blocking_run 不再把僵尸 run 当阻塞：同一目标可再跑 full-run。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)
    suite = ["fingerprint", "identity"]
    stale = store.create_run(target_id, ["identity", "fingerprint"], {})
    store.update_run(stale, status="running", started_at=time.time() - 3 * 3600)
    store.execute("UPDATE runs SET created_at=? WHERE id=?",
                  (time.time() - 3 * 3600, stale))

    assert panel_sync.find_blocking_run(store, target_id, suite)["id"] == stale
    dry = asyncio.run(panel_sync.full_run(cfg, store, stale_conf(tmp_path),
                                          dry_run=True, log=lambda _m: None))
    assert dry["would_run"] == []                          # 清理前：被僵尸 run 挡住

    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([]))
    report = run_sync(cfg, store, stale_conf(tmp_path))
    assert report["stale_runs"]["cleaned"] == 1
    assert panel_sync.find_blocking_run(store, target_id, suite) is None

    dry = asyncio.run(panel_sync.full_run(cfg, store, stale_conf(tmp_path),
                                          dry_run=True, log=lambda _m: None))
    assert dry["would_run"] == [target_id]                 # 清理后：可以再跑全量


def test_cli_stale_run_flags_override_and_config(tmp_path, monkeypatch, capsys):
    """CLI：配置阈值生效；--stale-run-minutes 覆盖；0 与 --no-cleanup-stale 关闭。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)
    suite = ["fingerprint", "identity"]
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts", fake_fetch([]))
    config_path = write_config(tmp_path, [], defaults={
        "panels": ["sub2api"], "suite_full": suite, "suite_patrol": ["consistency"],
        "interval_minutes": 30, "stale_run_minutes": 10})
    base = ["--config", str(config_path), "--no-discover", "--json"]

    # 20 分钟前的 running run：配置阈值 10 分钟 → 被清理
    run_id = add_stale_run(store, target_id, suite, age_seconds=20 * 60)
    code = panel_sync.main(base)
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["stale_runs"]["threshold_minutes"] == 10
    assert payload["sync"]["stale_runs"]["cleaned"] == 1
    assert store.get_run(run_id)["status"] == "failed"

    # 再造一条 20 分钟前的 run：CLI --stale-run-minutes 90 覆盖配置 → 不清理
    run_id2 = add_stale_run(store, target_id, suite, age_seconds=20 * 60)
    code = panel_sync.main(base + ["--stale-run-minutes", "90"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["sync"]["stale_runs"]["threshold_minutes"] == 90
    assert payload["sync"]["stale_runs"]["cleaned"] == 0
    assert store.get_run(run_id2)["status"] == "running"

    # --stale-run-minutes 0 与 --no-cleanup-stale 都关闭清理
    for extra in (["--stale-run-minutes", "0"], ["--no-cleanup-stale"]):
        code = panel_sync.main(base + extra)
        payload = json_payload(capsys)
        assert code == 0
        assert payload["sync"]["stale_runs"]["disabled"] is True
        assert payload["sync"]["stale_runs"]["cleaned"] == 0
        assert store.get_run(run_id2)["status"] == "running"


# ============================================================================
# 调度器诊断：异常必须打印到 stderr，且不影响其它目标 / schedule 推进
# ============================================================================
def load_scheduler_module() -> types.ModuleType:
    """导入 ``aichecker.engine.scheduler``。

    验证环境没装 pydantic/httpx（``aichecker.engine.__init__`` 会连带导入真引擎），
    此时按文件加载 scheduler，绕开包 ``__init__``；依赖齐全时走正常导入。
    """
    cached = globals().get("_SCHEDULER_MOD")
    if cached is not None:
        return cached
    import importlib
    import importlib.util
    try:
        module = importlib.import_module("aichecker.engine.scheduler")
    except ImportError:
        saved = sys.modules.get("aichecker.engine")
        package = types.ModuleType("aichecker.engine")
        package.__path__ = [str(ROOT / "aichecker" / "engine")]
        sys.modules["aichecker.engine"] = package
        try:
            spec = importlib.util.spec_from_file_location(
                "aichecker.engine.scheduler",
                ROOT / "aichecker" / "engine" / "scheduler.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules["aichecker.engine.scheduler"] = module
            spec.loader.exec_module(module)
        finally:
            if saved is None:
                sys.modules.pop("aichecker.engine", None)
            else:
                sys.modules["aichecker.engine"] = saved
            sys.modules.pop("aichecker.engine.scheduler", None)
    globals()["_SCHEDULER_MOD"] = module
    return module


class FakeSchedulerStore:
    """``Scheduler._tick`` 用的假 store：记录 schedule 推进，可控 target 启停。"""

    def __init__(self, targets: dict, schedule: dict, *, boom_on_list: bool = False):
        self.targets = {int(k): v for k, v in targets.items()}
        self.schedule = dict(schedule)
        self.boom_on_list = boom_on_list
        self.updated: list[tuple[int, dict]] = []

    def list_schedules(self) -> list[dict]:
        if self.boom_on_list:
            raise RuntimeError("查询调度就炸了")
        return [dict(self.schedule)]

    def get_target(self, target_id: int):
        return self.targets.get(int(target_id))

    def update_schedule(self, schedule_id: int, **fields) -> None:
        self.updated.append((int(schedule_id), dict(fields)))


class FakeSchedulerEngine:
    """``start_run`` 对指定 target 抛异常，其余记录并成功。"""

    def __init__(self, boom_target: int):
        self.boom_target = int(boom_target)
        self.started: list[int] = []

    def start_run(self, target_id, suite=None, config_overrides=None,
                  adapter_creds=None) -> int:
        if int(target_id) == self.boom_target:
            raise RuntimeError("启动就炸了")
        self.started.append(int(target_id))
        return len(self.started)


def test_scheduler_tick_reports_failure_and_keeps_going(tmp_path, capsys):
    """单目标异常：打印到 stderr 后继续其它目标，enabled 校验不变，schedule 照常推进。"""
    scheduler_mod = load_scheduler_module()
    cfg, _unused = make_env(tmp_path)
    store = FakeSchedulerStore(
        targets={1: {"id": 1, "enabled": 1}, 2: {"id": 2, "enabled": 1},
                 3: {"id": 3, "enabled": 0}, 4: {"id": 4, "enabled": 1}},
        schedule={"id": 7, "enabled": 1, "next_run_at": 0,
                  "interval_minutes": 15, "suite": ["consistency"],
                  "target_ids": [1, 2, 3, 4]})
    engine = FakeSchedulerEngine(boom_target=2)
    scheduler = scheduler_mod.Scheduler(cfg, store, engine)

    asyncio.run(scheduler._tick())

    assert engine.started == [1, 4]               # 异常目标跳过；停用目标不启动
    err = capsys.readouterr().err
    assert "target #2" in err
    assert "RuntimeError" in err and "启动就炸了" in err
    assert store.updated and store.updated[0][0] == 7
    _, fields = store.updated[0]
    assert fields["next_run_at"] - fields["last_run_at"] == 15 * 60


def test_scheduler_loop_reports_error_and_keeps_ticking(tmp_path, monkeypatch, capsys):
    """_loop：_tick 抛异常打印 stderr 后继续下一轮（不再静默吞掉）。"""
    scheduler_mod = load_scheduler_module()
    cfg, _unused = make_env(tmp_path)
    store = FakeSchedulerStore(targets={}, schedule={"id": 1, "enabled": 1},
                               boom_on_list=True)
    scheduler = scheduler_mod.Scheduler(cfg, store, object())

    class _StopTest(Exception):
        pass

    calls = {"n": 0}

    async def fake_sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise _StopTest("stop")

    stub = types.SimpleNamespace(CancelledError=asyncio.CancelledError,
                                 sleep=fake_sleep)
    monkeypatch.setattr(scheduler_mod, "asyncio", stub)

    with pytest.raises(_StopTest):
        asyncio.run(scheduler._loop())

    assert calls["n"] == 2                        # 异常后确实又跑了一轮
    err = capsys.readouterr().err
    assert err.count("轮询异常") == 2
    assert "RuntimeError" in err and "查询调度就炸了" in err


def test_scheduler_start_uses_running_loop_without_warning(tmp_path, monkeypatch,
                                                           capsys):
    """事件循环内 start()：正常挂任务，无 stderr 警告。"""
    scheduler_mod = load_scheduler_module()
    cfg, store = make_env(tmp_path)
    scheduler = scheduler_mod.Scheduler(cfg, store, object())

    async def fake_loop():
        return None

    async def scenario():
        monkeypatch.setattr(scheduler, "_loop", fake_loop)
        scheduler.start()
        assert scheduler._task is not None
        await scheduler._task

    asyncio.run(scenario())
    assert scheduler._task.done()
    assert capsys.readouterr().err == ""


def test_scheduler_start_warns_when_falling_back_to_get_event_loop(tmp_path,
                                                                   monkeypatch,
                                                                   capsys):
    """无运行循环：回落到 get_event_loop() 并打印明确警告。"""
    scheduler_mod = load_scheduler_module()
    cfg, store = make_env(tmp_path)
    scheduler = scheduler_mod.Scheduler(cfg, store, object())
    loop = asyncio.new_event_loop()

    async def fake_loop():
        return None

    def no_running_loop():
        raise RuntimeError("no running loop")

    monkeypatch.setattr(scheduler, "_loop", fake_loop)
    monkeypatch.setattr(asyncio, "get_running_loop", no_running_loop)
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
    try:
        assert scheduler.start() is None
        assert scheduler._task is not None
        loop.run_until_complete(scheduler._task)  # 收尾，避免 pending 任务告警
        assert scheduler._task.done()
    finally:
        loop.close()
    err = capsys.readouterr().err
    assert "警告" in err and "get_event_loop" in err


def test_scheduler_start_warns_and_skips_when_no_loop_at_all(tmp_path, monkeypatch,
                                                             capsys):
    """完全没有可用事件循环：打印警告、不创建任务（返回 None）。"""
    scheduler_mod = load_scheduler_module()
    cfg, store = make_env(tmp_path)
    scheduler = scheduler_mod.Scheduler(cfg, store, object())

    def no_loop(*_args, **_kwargs):
        raise RuntimeError("no event loop")

    monkeypatch.setattr(asyncio, "get_running_loop", no_loop)
    monkeypatch.setattr(asyncio, "get_event_loop", no_loop)
    assert scheduler.start() is None
    assert scheduler._task is None
    err = capsys.readouterr().err
    assert "警告" in err and "调度器未启动" in err


# ============================================================================
# 报告对账：index.json / run-<id>.json 与数据库 runs 的漂移（默认只报告）
# ============================================================================
def export_one_run(tmp_path: pathlib.Path) -> tuple[Config, Store, int, pathlib.Path]:
    """建目标 + finished run 并导出，返回 (cfg, store, run_id, reports_dir)。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)
    run_id = store.create_run(target_id, ["identity"], {})
    store.update_run(run_id, status="done", finished_at=100.0,
                     summary={"overall_status": "pass"})
    report = panel_sync.export_reports(cfg, store, log=lambda _m: None)
    assert report["exported"] == [run_id]
    reports_dir = pathlib.Path(cfg.evidence_dir) / panel_sync.REPORT_DIR_NAME
    return cfg, store, run_id, reports_dir


def test_export_reports_reports_drift_without_pruning(tmp_path, monkeypatch, capsys):
    """默认只报告：索引指向已删除 run 的条目 + 无主文件；绝不删除。"""
    cfg, store, run_id, reports_dir = export_one_run(tmp_path)
    # 运维手工删掉 run 行（索引条目与 run-<id>.json 留着），再造一个无主文件
    store.execute("DELETE FROM runs WHERE id=?", (run_id,))
    orphan_file = reports_dir / "run-777.json"
    orphan_file.write_text("{}", encoding="utf-8")

    logs: list[str] = []
    report = panel_sync.export_reports(cfg, store, log=logs.append)
    assert report["orphan_entries"] == [run_id]
    assert report["orphan_files"] == ["run-777.json"]
    assert report["pruned_entries"] == 0 and report["pruned_files"] == 0
    assert report["prune_orphans"] is False
    assert any("报告对账：索引 1 条，其中指向已删除 run 的 1 条；无主文件 1 个" in line
               for line in logs)
    # 未删任何东西
    assert (reports_dir / f"run-{run_id}.json").exists()
    assert orphan_file.exists()
    index = json.loads((reports_dir / "index.json").read_text(encoding="utf-8"))
    assert [entry["run_id"] for entry in index["reports"]] == [run_id]

    # CLI 接线：不带 --prune-orphans 时也绝不删除
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    code = panel_sync.main(["--config", str(tmp_path / "nope.yaml"), "--no-discover",
                            "--json", "--export-reports"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["export"]["orphan_entries"] == [run_id]
    assert payload["export"]["pruned_entries"] == 0
    assert (reports_dir / f"run-{run_id}.json").exists()


def test_export_reports_prune_orphans_deletes_and_is_idempotent(tmp_path, monkeypatch,
                                                                capsys):
    """--prune-orphans：删除漂移的索引条目与文件（含无主文件），重复执行幂等。"""
    cfg, store, run_id, reports_dir = export_one_run(tmp_path)
    store.execute("DELETE FROM runs WHERE id=?", (run_id,))
    orphan_file = reports_dir / "run-777.json"
    orphan_file.write_text("{}", encoding="utf-8")

    logs: list[str] = []
    report = panel_sync.export_reports(cfg, store, log=logs.append, prune_orphans=True)
    assert report["pruned_entries"] == 1
    assert report["pruned_files"] == 2                    # run-<run_id>.json + run-777.json
    assert report["errors"] == []
    assert not (reports_dir / f"run-{run_id}.json").exists()
    assert not orphan_file.exists()
    index = json.loads((reports_dir / "index.json").read_text(encoding="utf-8"))
    assert index["reports"] == [] and index["count"] == 0
    assert any("--prune-orphans 删除索引条目 1 条、无主文件 2 个" in line
               for line in logs)

    again = panel_sync.export_reports(cfg, store, log=lambda _m: None, prune_orphans=True)
    assert again["pruned_entries"] == 0 and again["pruned_files"] == 0
    assert again["errors"] == []                          # 幂等：不重复删除、不报错

    # CLI 接线：--prune-orphans 与 --export-reports 搭配生效
    store.execute("DELETE FROM runs WHERE id=?", (run_id,))   # 已无行，再扫一次
    monkeypatch.setattr(panel_sync, "load_config", lambda *a, **k: cfg)
    code = panel_sync.main(["--config", str(tmp_path / "nope.yaml"), "--no-discover",
                            "--json", "--export-reports", "--prune-orphans"])
    payload = json_payload(capsys)
    assert code == 0
    assert payload["export"]["prune_orphans"] is True
    assert payload["export"]["pruned_files"] == 0


def test_export_reports_no_drift_reports_zero_and_keeps_files(tmp_path):
    """无漂移：照常打 0 行，文件内容与索引不变；非 run-*.json 不算无主。"""
    cfg, store, run_id, reports_dir = export_one_run(tmp_path)
    exported_path = reports_dir / f"run-{run_id}.json"
    before = exported_path.read_bytes()
    (reports_dir / "notes.txt").write_text("keep", encoding="utf-8")
    (reports_dir / "run-abc.json").write_text("keep", encoding="utf-8")

    logs: list[str] = []
    report = panel_sync.export_reports(cfg, store, log=logs.append)
    assert report["orphan_entries"] == [] and report["orphan_files"] == []
    assert report["pruned_entries"] == 0 and report["pruned_files"] == 0
    assert any("报告对账：索引 1 条，其中指向已删除 run 的 0 条；无主文件 0 个" in line
               for line in logs)
    assert exported_path.read_bytes() == before
    assert (reports_dir / "notes.txt").exists()
    assert (reports_dir / "run-abc.json").exists()        # 非数字 id 不当无主文件处理


# ============================================================================
# 已启用但账号已不在面板调度中：只警告，绝不自动停用
# ============================================================================
def test_enabled_target_with_account_off_panel_schedule_warns_only(tmp_path,
                                                                   monkeypatch):
    """账号被面板停用/删除：汇报警告 + 结构化字段；目标 enabled 保持不动。"""
    cfg, store = make_env(tmp_path)
    instance_id = add_instance(store)
    target_id = add_panel_target(store, instance_id)      # enabled=1，account_id="11"
    conf = stale_conf(tmp_path)

    # 面板里账号 11 已消失（只剩另一个调度中账号）→ 只警告
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(12, "other-pool", models=["m-2"])]))
    logs: list[str] = []
    report = run_sync(cfg, store, conf)
    panel_sync._print_sync_report(report, logs.append)

    assert store.get_target(target_id)["enabled"] == 1     # 状态未被自动改
    orphans = report["orphan_enabled_targets"]
    assert [item["target_id"] for item in orphans] == [target_id]
    assert orphans[0] == {"target_id": target_id, "instance_id": instance_id,
                          "account_id": "11", "account_name": "", "model": "m-1"}
    warning = next(line for line in logs if line.startswith("注意："))
    assert "1 个已启用目标对应的账号已不在面板调度中" in warning
    assert f"target #{target_id}(inst={instance_id} acct=11)" in warning
    assert any("--disable --account" in note for note in report["notes"])
    assert target_id in store.list_schedules()[0]["target_ids"]   # 调度也未被改

    # 反例：账号仍在调度中 → 不产生该警告
    monkeypatch.setattr(panel_sync, "fetch_instance_accounts",
                        fake_fetch([make_account(11, PANEL_URL, models=["m-1"])]))
    report2 = run_sync(cfg, store, conf, log=lambda _m: None)
    assert report2["orphan_enabled_targets"] == []
    assert store.get_target(target_id)["enabled"] == 1

    # 反例：--instance 过滤导致本轮没扫这个实例 → 无法判定，不误报
    report3 = run_sync(cfg, store, conf, filter_instances=["no-such-instance"])
    assert report3["orphan_enabled_targets"] == []


def test_orphan_warning_lists_at_most_ten_targets():
    """警告行最多列 10 个目标，其余省略；数量仍是完整值。"""
    report = {"orphan_enabled_targets": [
        {"target_id": i, "instance_id": 1, "account_id": str(i),
         "account_name": f"acct-{i}", "model": "m-1"}
        for i in range(1, 13)]}
    logs: list[str] = []
    panel_sync._print_sync_report(report, logs.append)
    warning = next(line for line in logs if line.startswith("注意："))
    assert "12 个已启用目标对应的账号已不在面板调度中" in warning
    assert warning.count("target #") == 10
    assert "其余 2 个省略" in warning
