"""sub2api 适配器 PG 只读查询：账号表不能被单页上限截断。

背景（vps5 实测）：面板 accounts 14331 行，其中 apikey 只有 39 个，其余是 oauth。
原实现用 ``LIMIT 500 ORDER BY id DESC`` 取账号，最新 500 条全是 OAuth，于是
"正在调度的 apikey 账号" 恒为 0 —— 面板接入实际不会产生任何检测目标。
这里锁住 ``limit=0`` = 不加 LIMIT 的语义，防止回归。

不连真库：只桩掉 ``_table_columns`` / ``_pg_query``，检查生成的 SQL。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aichecker.adapters import sub2api as mod  # noqa: E402

ALL_ACCOUNT_COLUMNS = {
    "id", "name", "platform", "type", "status", "schedulable", "extra",
    "credentials", "priority", "concurrency", "rate_multiplier", "models",
    "group_id", "created_at",
}


@pytest.fixture()
def sql_log(monkeypatch):
    """桩掉列探测与查询执行，收集生成的 SQL。"""
    seen: list[str] = []
    monkeypatch.setattr(mod, "_table_columns",
                        lambda dsn, table: set(ALL_ACCOUNT_COLUMNS))
    monkeypatch.setattr(mod, "_pg_query",
                        lambda dsn, sql: (seen.append(sql), [{"id": 1}]) and [{"id": 1}])
    return seen


def test_pg_select_limit_zero_omits_limit_clause(sql_log):
    mod._pg_select("dsn", "accounts", {"id": "id"}, limit=0, order_by="id")
    assert "LIMIT" not in sql_log[-1]
    assert 'ORDER BY "id" DESC' in sql_log[-1]


def test_pg_select_keeps_limit_when_asked(sql_log):
    mod._pg_select("dsn", "accounts", {"id": "id"}, limit=500, order_by="id")
    assert "LIMIT 500" in sql_log[-1]


def test_account_queries_read_every_row(sql_log, monkeypatch):
    """两个账号通道（元数据 / 含凭据）都必须取全量。"""
    monkeypatch.setattr(mod, "_pg_account_group_names", lambda dsn: {})
    mod._pg_accounts("dsn")
    mod._pg_accounts_raw("dsn")
    assert len(sql_log) == 2, sql_log
    for sql in sql_log:
        assert "FROM \"accounts\"" in sql
        assert "LIMIT" not in sql, sql


def test_usage_logs_still_limited(sql_log):
    """用量日志是高频大表，必须保持分页上限，别把上面那条改法顺手套过来。"""
    mod._pg_usage_logs("dsn", since_ts=0, limit=200)
    assert "LIMIT 200" in sql_log[-1]
