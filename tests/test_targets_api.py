"""Web API tests: 检测目标筛选（filters/facets）与人工启停（bulk_toggle/PATCH）。

覆盖：
* ``GET /api/targets`` 的 instance_id / account_type / account / enabled / q /
  source 过滤（单独与组合）、``facets`` 只列实际出现过的值、``total`` /
  ``enabled_count``；
* ``POST /api/targets/bulk_toggle`` 按 id、按 filters 生效，filters 为空返回 400，
  幂等，且只写 enabled；
* ``PATCH /api/targets/{id}`` 白名单（非法字段 400）、enabled 支持 bool/0/1、
  返回更新后的目标；
* 所有响应都脱敏（不得出现明文 api_key）。

不依赖网络/容器：app 模块的 store 指向 tmp_path 下的临时库（与
``tests/test_account_targets.py`` 同一手法）。需要 fastapi + httpx；
缺失时整个文件 skip（消息里给出安装命令），不会假绿。
"""
from __future__ import annotations

import importlib
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aichecker.config import Config  # noqa: E402
from aichecker.store import Store  # noqa: E402

try:  # pragma: no cover - 依赖缺失时明确 skip 而不是报一堆 ImportError
    from fastapi.testclient import TestClient
except Exception as exc:  # pragma: no cover
    pytest.skip(f"需要 fastapi/httpx（python -m pip install fastapi httpx）：{exc}",
                allow_module_level=True)

T1_KEY = "sk-LIVE-9f3a2b7c8d"
T2_KEY = "sk-secret-abcdefghijkl"
T6_KEY = "sk-tiny"


def _add(store: Store, name: str, *, instance_id=None, model="m-1",
         base_url="https://up.example/v1", api_key="", enabled=True,
         protocol="openai_chat", extra=None) -> int:
    return store.add_target(
        name=name, instance_id=instance_id, model=model, base_url=base_url,
        api_key=api_key, enabled=enabled, protocol=protocol, declared_model=model,
        headers={}, extra=extra or {})


def _seed(store: Store) -> dict[str, int]:
    """六个目标，覆盖：两种实例 / 两种账号类型 / 缺失字段 / 旧行（无 extra）。"""
    inst1 = store.upsert_instance(kind="new-api", base_url="http://127.0.0.1:3000",
                                  title="panel-a", version="v0.9", source="manual",
                                  confidence=0.9, evidence=[], meta={})
    inst2 = store.upsert_instance(kind="sub2api", base_url="http://127.0.0.1:8080",
                                  title="panel-b", version="1.4", source="manual",
                                  confidence=0.9, evidence=[], meta={})
    ids = {
        "t1": _add(store, "yyt:gpt-4o-mini", instance_id=inst1, model="gpt-4o-mini",
                   base_url="https://yyt.im/v1", api_key=T1_KEY, enabled=True,
                   extra={"source": "panel_sync", "account_type": "apikey",
                          "account_id": "11", "account_name": "https://yyt.im",
                          "config_match": "yyt"}),
        "t2": _add(store, "ds:deepseek-chat", instance_id=inst1, model="deepseek-chat",
                   base_url="https://api.deepseek.com/v1", api_key=T2_KEY, enabled=False,
                   extra={"source": "panel_sync", "account_type": "apikey",
                          "account_id": "12", "account_name": "https://api.deepseek.com"}),
        "t3": _add(store, "claude-pool:claude-sonnet-4-5", instance_id=inst2,
                   model="claude-sonnet-4-5", base_url="https://api.anthropic.com",
                   protocol="anthropic_messages", enabled=True,
                   extra={"account_type": "OAuth", "account_id": "21",
                          "account_name": "claude-pool"}),
        # 旧行：没有 instance_id、没有 extra
        "t4": _add(store, "legacy-target", model="qwen-max",
                   base_url="http://192.168.1.9:8000/v1", enabled=False),
        "t5": _add(store, "gemini-pool:gemini-2.5-pro", instance_id=inst2,
                   model="gemini-2.5-pro",
                   base_url="https://generativelanguage.googleapis.com", enabled=True,
                   extra={"source": "panel-account", "account_type": "",
                          "account_id": "22", "account_name": "gemini-pool"}),
        "t6": _add(store, "yyt:gpt-4o-mini-alt", instance_id=inst1, model="gpt-4o-mini",
                   base_url="https://yyt.im/v1", api_key=T6_KEY, enabled=True,
                   extra={"source": "panel_sync", "account_type": "apikey",
                          "account_id": "11", "account_name": "https://yyt.im"}),
    }
    return ids


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时库 + TestClient；app 模块的 store/cfg 指向本次测试的实例。"""
    cfg = Config({"storage": {"db_path": str(tmp_path / "targets.db"),
                              "evidence_dir": str(tmp_path / "evidence")},
                  "server": {"api_token": ""}})
    store = Store(cfg)
    app_mod = importlib.import_module("aichecker.web.app")
    monkeypatch.setattr(app_mod, "store", store, raising=True)
    monkeypatch.setattr(app_mod, "cfg", cfg, raising=True)
    ids = _seed(store)
    client = TestClient(app_mod.app)
    return store, client, ids


def _names(data) -> list[str]:
    return sorted(t["name"] for t in data["targets"])


# ----------------------------------------------------------------- filters
@pytest.mark.parametrize("query,expected", [
    ({}, ["claude-pool:claude-sonnet-4-5", "ds:deepseek-chat",
          "gemini-pool:gemini-2.5-pro", "legacy-target", "yyt:gpt-4o-mini",
          "yyt:gpt-4o-mini-alt"]),
    ({"instance_id": 1}, ["ds:deepseek-chat", "yyt:gpt-4o-mini",
                          "yyt:gpt-4o-mini-alt"]),
    ({"instance_id": 2}, ["claude-pool:claude-sonnet-4-5",
                          "gemini-pool:gemini-2.5-pro"]),
    ({"account_type": "apikey"}, ["ds:deepseek-chat", "yyt:gpt-4o-mini",
                                  "yyt:gpt-4o-mini-alt"]),
    ({"account_type": "APIKEY"}, ["ds:deepseek-chat", "yyt:gpt-4o-mini",
                                  "yyt:gpt-4o-mini-alt"]),          # 忽略大小写
    ({"account_type": "oauth"}, ["claude-pool:claude-sonnet-4-5"]),
    # 缺失/空 account_type 归为 unknown，可以筛出来
    ({"account_type": "unknown"}, ["gemini-pool:gemini-2.5-pro", "legacy-target"]),
    ({"account": "yyt.im"}, ["yyt:gpt-4o-mini", "yyt:gpt-4o-mini-alt"]),
    ({"account": "deepseek"}, ["ds:deepseek-chat"]),               # account_name 子串
    ({"account": "11"}, ["yyt:gpt-4o-mini", "yyt:gpt-4o-mini-alt"]),  # account_id
    ({"account": "claude-pool"}, ["claude-pool:claude-sonnet-4-5"]),
    ({"account": "legacy"}, ["legacy-target"]),                    # target.name
    ({"enabled": True}, ["claude-pool:claude-sonnet-4-5",
                         "gemini-pool:gemini-2.5-pro", "yyt:gpt-4o-mini",
                         "yyt:gpt-4o-mini-alt"]),
    ({"enabled": "false"}, ["ds:deepseek-chat", "legacy-target"]),
    ({"q": "gpt-4o"}, ["yyt:gpt-4o-mini", "yyt:gpt-4o-mini-alt"]),
    ({"q": "192.168"}, ["legacy-target"]),                         # base_url
    ({"q": "anthropic"}, ["claude-pool:claude-sonnet-4-5"]),
    ({"source": "panel_sync"}, ["ds:deepseek-chat", "yyt:gpt-4o-mini",
                                "yyt:gpt-4o-mini-alt"]),
    ({"source": "manual"}, ["claude-pool:claude-sonnet-4-5", "legacy-target"]),
    ({"source": "panel-account"}, ["gemini-pool:gemini-2.5-pro"]),
    # 组合
    ({"instance_id": 1, "enabled": "false"}, ["ds:deepseek-chat"]),
    ({"account_type": "apikey", "q": "deepseek"}, ["ds:deepseek-chat"]),
    ({"source": "panel_sync", "enabled": True},
     ["yyt:gpt-4o-mini", "yyt:gpt-4o-mini-alt"]),
    ({"instance_id": 2, "account_type": "unknown"},
     ["gemini-pool:gemini-2.5-pro"]),
    ({"q": "pool", "enabled": True},
     ["claude-pool:claude-sonnet-4-5", "gemini-pool:gemini-2.5-pro"]),
    ({"q": "does-not-exist"}, []),
])
def test_list_targets_filters(env, query, expected):
    store, client, ids = env
    resp = client.get("/api/targets", params=query)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert set(data) >= {"targets", "facets", "total", "enabled_count"}
    assert _names(data) == sorted(expected), (query, _names(data))
    assert data["total"] == len(expected)
    assert data["enabled_count"] == sum(1 for t in data["targets"] if t["enabled"])
    # facets 始终按"全部目标"统计，不受当前筛选影响
    assert data["facets"]["account_types"], data["facets"]


def test_facets_only_list_values_that_occur(env):
    store, client, ids = env
    # 没有任何目标的实例不应出现在 facets 里
    store.upsert_instance(kind="one-api", base_url="http://127.0.0.1:3999",
                          title="empty", version="", source="manual",
                          confidence=0.5, evidence=[], meta={})
    facets = client.get("/api/targets").json()["facets"]
    assert sorted(i["id"] for i in facets["instances"]) == [1, 2]
    by_id = {i["id"]: i for i in facets["instances"]}
    assert by_id[1]["kind"] == "new-api"
    assert by_id[1]["base_url"] == "http://127.0.0.1:3000"
    # 出现次数降序，其次字典序
    assert facets["account_types"] == ["apikey", "unknown", "OAuth"]
    assert facets["accounts"] == ["https://yyt.im", "claude-pool",
                                  "gemini-pool", "https://api.deepseek.com"]
    assert facets["sources"] == ["panel_sync", "manual", "panel-account"]


def test_list_targets_rejects_bad_params(env):
    store, client, ids = env
    assert client.get("/api/targets", params={"instance_id": "abc"}).status_code == 422


# ------------------------------------------------------------------ masking
def test_responses_never_leak_api_key(env):
    store, client, ids = env
    resp = client.get("/api/targets")
    assert T1_KEY not in resp.text and T2_KEY not in resp.text
    for target in resp.json()["targets"]:
        assert "api_key" not in target
        assert "api_key_masked" in target
    masked = {t["name"]: t["api_key_masked"] for t in resp.json()["targets"]}
    assert masked["yyt:gpt-4o-mini"] == "sk-L...7c8d"
    assert masked["yyt:gpt-4o-mini-alt"] == "*******"          # 短 key 全打码
    assert masked["legacy-target"] == ""


# -------------------------------------------------------------------- PATCH
def test_patch_enabled_accepts_bool_and_int(env):
    store, client, ids = env
    target_id = ids["t1"]
    for value, expected in ((False, 0), (0, 0), (True, 1), (1, 1), ("false", 0),
                            ("true", 1)):
        resp = client.patch(f"/api/targets/{target_id}", json={"enabled": value})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["target"]["enabled"] == expected, (value, body)
        assert body["target"]["api_key_masked"] == "sk-L...7c8d"
        assert T1_KEY not in resp.text
        assert store.get_target(target_id)["enabled"] == expected
    # 过滤条件与 PATCH 结果一致
    assert _names(client.get("/api/targets", params={"enabled": "true"}).json()) == \
        ["claude-pool:claude-sonnet-4-5", "gemini-pool:gemini-2.5-pro",
         "yyt:gpt-4o-mini", "yyt:gpt-4o-mini-alt"]


def test_patch_whitelist_and_field_updates(env):
    store, client, ids = env
    target_id = ids["t4"]
    before = store.get_target(target_id)
    resp = client.patch(f"/api/targets/{target_id}", json={
        "name": "legacy-renamed", "declared_family": "qwen",
        "declared_tier": "mid", "extra": {"source": "manual", "account_type": "apikey"},
        "instance_id": 2, "channel_id": 7, "enabled": 1})
    assert resp.status_code == 200, resp.text
    after = store.get_target(target_id)
    assert after["name"] == "legacy-renamed"
    assert after["declared_family"] == "qwen"
    assert after["declared_tier"] == "mid"
    assert after["extra"]["account_type"] == "apikey"
    assert after["instance_id"] == 2 and after["channel_id"] == 7
    assert after["enabled"] == 1
    # 未提交的字段保持原样
    assert after["model"] == before["model"]
    assert after["base_url"] == before["base_url"]
    assert after["protocol"] == before["protocol"]


def test_patch_only_enabled_keeps_everything_else(env):
    store, client, ids = env
    target_id = ids["t2"]
    before = store.get_target(target_id)
    resp = client.patch(f"/api/targets/{target_id}", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    after = store.get_target(target_id)
    changed = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    assert set(changed) == {"enabled"}
    # 目标不存在 -> 404
    assert client.patch("/api/targets/999999", json={"enabled": True}).status_code == 404


@pytest.mark.parametrize("payload", [
    {"bogus": 1},                 # 非法字段
    {"id": 3},                    # id 不在白名单（不接受改主键）
    {"enabled": "maybe"},         # enabled 只接受 bool/0/1
    {"enabled": 2},
    {"headers": "not-json"},      # headers 必须是对象
    {"extra": ["x"]},
    {"model": 123},
    {"instance_id": "abc"},
])
def test_patch_rejects_bad_payload(env, payload):
    store, client, ids = env
    resp = client.patch(f"/api/targets/{ids['t1']}", json=payload)
    assert resp.status_code == 400, (payload, resp.status_code, resp.text)
    assert resp.json()["detail"]


# ------------------------------------------------------------- bulk_toggle
def test_bulk_toggle_by_ids_only_writes_enabled(env):
    store, client, ids = env
    picked = [ids["t1"], ids["t6"]]
    before = {tid: store.get_target(tid) for tid in picked}
    resp = client.post("/api/targets/bulk_toggle",
                       json={"target_ids": picked, "enabled": False})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["updated"] == 2 and body["changed"] == 2
    assert body["target_ids"] == sorted(picked)
    for tid in picked:
        after = store.get_target(tid)
        assert after["enabled"] == 0
        changed = {k: (before[tid][k], after[k]) for k in before[tid]
                   if before[tid][k] != after[k]}
        assert set(changed) == {"enabled"}, changed
    # 幂等：重复调用状态不变，changed 归零
    again = client.post("/api/targets/bulk_toggle",
                        json={"target_ids": picked, "enabled": False}).json()
    assert again["updated"] == 2 and again["changed"] == 0
    assert all(store.get_target(tid)["enabled"] == 0 for tid in picked)
    # 只作用于给定 id：其它目标不受影响
    assert store.get_target(ids["t3"])["enabled"] == 1


def test_bulk_toggle_by_filters(env):
    store, client, ids = env
    resp = client.post("/api/targets/bulk_toggle",
                       json={"filters": {"instance_id": 2}, "enabled": False})
    assert resp.status_code == 200, resp.text
    assert resp.json()["target_ids"] == sorted([ids["t3"], ids["t5"]])
    assert store.get_target(ids["t3"])["enabled"] == 0
    assert store.get_target(ids["t5"])["enabled"] == 0
    assert store.get_target(ids["t1"])["enabled"] == 1
    # 按账号类型 + 状态组合筛选后启用
    resp = client.post("/api/targets/bulk_toggle", json={
        "filters": {"account_type": "apikey", "enabled": False}, "enabled": True})
    assert resp.json()["updated"] == 1
    assert resp.json()["target_ids"] == [ids["t2"]]
    assert store.get_target(ids["t2"])["enabled"] == 1
    # 按关键字命中 0 个：正常返回，不报错
    empty = client.post("/api/targets/bulk_toggle", json={
        "filters": {"q": "no-such-target"}, "enabled": False}).json()
    assert empty["updated"] == 0 and empty["target_ids"] == []


def test_bulk_toggle_by_ids_wins_over_filters(env):
    store, client, ids = env
    resp = client.post("/api/targets/bulk_toggle", json={
        "target_ids": [ids["t3"]], "filters": {"instance_id": 2}, "enabled": False})
    assert resp.json()["target_ids"] == [ids["t3"]]
    assert store.get_target(ids["t3"])["enabled"] == 0
    assert store.get_target(ids["t5"])["enabled"] == 1     # filters 不再单独生效


def test_bulk_toggle_unknown_ids_are_ignored(env):
    store, client, ids = env
    body = client.post("/api/targets/bulk_toggle",
                       json={"target_ids": [999999], "enabled": False}).json()
    assert body["ok"] is True and body["updated"] == 0 and body["target_ids"] == []


@pytest.mark.parametrize("payload,needle", [
    ({"filters": {}, "enabled": False}, "filters 为空"),
    ({"filters": {"instance_id": None, "q": ""}, "enabled": False}, "filters 为空"),
    ({}, "enabled"),
    ({"filters": {"instance_id": 1}}, "enabled"),
    ({"filters": {"instance_id": 1}, "enabled": "maybe"}, "enabled"),
    ({"filters": {"instance_id": 1}, "enabled": None}, "enabled"),
    ({"filters": ["instance_id"], "enabled": False}, "filters"),
    ({"filters": {"instance_id": 1}, "enabled": False, "target_ids": "1,2"}, "target_ids"),
    ({"filters": {"instance_id": 1}, "enabled": False, "target_ids": ["abc"]}, "target_ids"),
])
def test_bulk_toggle_rejects_bad_requests(env, payload, needle):
    store, client, ids = env
    resp = client.post("/api/targets/bulk_toggle", json=payload)
    assert resp.status_code == 400, (payload, resp.status_code, resp.text)
    assert needle in resp.json()["detail"], resp.text
    # 被拒绝的请求不得改动任何目标
    assert all(t["enabled"] == 1 for t in store.list_targets()
               if t["id"] in (ids["t1"], ids["t3"], ids["t5"], ids["t6"]))


def test_bulk_toggle_refused_call_does_not_touch_whole_table(env):
    store, client, ids = env
    before = {t["id"]: t["enabled"] for t in store.list_targets()}
    assert client.post("/api/targets/bulk_toggle",
                       json={"filters": {}, "enabled": False}).status_code == 400
    assert {t["id"]: t["enabled"] for t in store.list_targets()} == before


# --------------------------------------------------- 现有语义未被破坏
def test_existing_target_flows_still_work(env):
    store, client, ids = env
    # GET 不带参数 -> 仍是全部目标（旧前端/旧调用方依赖）
    data = client.get("/api/targets").json()
    assert len(data["targets"]) == 6
    for target in data["targets"]:
        assert {"id", "name", "model", "enabled"} <= set(target)
    # 新建目标仍可用（POST 校验必填字段）
    assert client.post("/api/targets", json={}).status_code == 400
    created = client.post("/api/targets", json={
        "base_url": "https://new.example/v1", "model": "gpt-4o-mini",
        "extra": {"source": "manual"}})
    assert created.status_code == 200 and created.json()["ok"] is True
    assert _names(client.get("/api/targets", params={"q": "new.example"}).json()) == \
        ["gpt-4o-mini@https://new.example/v1"]
    # DELETE 仍可用
    assert client.delete(f"/api/targets/{created.json()['target_id']}").status_code == 200
    # 实例列表接口未受影响（facets 的数据源）
    instances = client.get("/api/instances").json()["instances"]
    assert {i["kind"] for i in instances} == {"new-api", "sub2api"}
