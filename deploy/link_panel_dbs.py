"""把面板 SQLite 关联到 ai-checker 实例（容器内运行）。

背景：new-api 与 one-api 的 SQLite 文件名都叫 ``one-api.db``，两者同时部署时
发现层的 ``link_databases_to_instances`` 因"候选项多于一个"而跳过关联，
导致实例 meta 里没有 ``db_path`` —— 而 new-api / one-api 的**渠道 key 只能从库里读**
（面板接口不回传 key），没有它就无法做账户直连检测。

面板种类判别优先级（由强到弱）：

1. ``options`` 表的**自述名**：新 new-api 用 ``system_name``，one-api / 旧版用
   ``SystemName``（大小写都试）。注意：两个面板都可能从未设置过自述名
   （one-api 的 ``options`` 表甚至可能是空的），因此必须有后面的兜底；
2. ``options`` 里其它"值像名字且含 api"的行（例如管理员自定义的非标准键）；
3. **库结构与版本**：``channels`` 扩展列（new-api 有 ``settings``/``setting``，
   one-api 只有 ``config``/``system_prompt``）、new-api 专有表
   （``setups``/``casbin_rule``/``system_instances``…）、``setups.version``；
4. 目录名兜底（路径里含 new-api / one-api）。

命中 1/2/4 时用的是面板"自称"；命中 3 时给出规范名（``New API``/``One API``）
并在 source 里注明来源。把 ``db_path`` 写进实例 meta。幂等：已有 ``db_path`` 的
实例不改路径；仅当 ``meta.db_system_name`` 为空时补写该非关键字段。

用法（容器内）::

    python deploy/link_panel_dbs.py                 # 默认扫 /panels
    python deploy/link_panel_dbs.py --root /panels --json
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import sys
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from aichecker.config import load_config  # noqa: E402
from aichecker.store import Store  # noqa: E402

# 自述名 -> 实例 kind（两个面板都用 options 表存 key/value）
SYSTEM_NAME_KINDS = {
    "new api": "new-api",
    "new-api": "new-api",
    "newapi": "new-api",
    "one api": "one-api",
    "one-api": "one-api",
    "oneapi": "one-api",
}

# options 表里"自述名"的候选键（统一小写比较；新 new-api=system_name，
# one-api 与旧版 new-api=SystemName，其余为不同 fork 的别名）
SYSTEM_NAME_KEYS = (
    "system_name", "systemname", "system-name", "system name",
    "site_name", "sitename", "site-name", "sitename",
    "brand_name", "brandname",
)

# 库结构兜底：new-api 是 one-api 的超集，判定顺序固定为 new-api -> one-api
SCHEMA_KIND_MARKERS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("new-api", ("setups", "casbin_rule", "system_instances", "two_fas",
                 "passkey_credentials", "subscription_plans", "perf_metrics",
                 "checkins", "top_ups", "audit_logs", "midjourneys"),
     "New API"),
    ("one-api", ("redemptions", "tokens", "abilities"), "One API"),
)

# channels 扩展列（新 new-api 独有）与老 one-api 独有列
_NEWAPI_CHANNEL_COLS = ("settings", "setting", "param_override", "header_override",
                        "status_code_mapping", "channel_info")
_ONEAPI_CHANNEL_COLS = ("config", "system_prompt")


def _looks_like_name(value: str, *, max_len: int = 64) -> bool:
    text = (value or "").strip()
    if not text or len(text) > max_len or "\n" in text or "<" in text:
        return False
    return text.lower() not in {"true", "false", "none", "null", "0", "1"}


def _table_names(con: sqlite3.Connection) -> set[str]:
    try:
        return {str(row[0]).strip().lower() for row in
                con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return set()


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]).strip().lower()
                for row in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _read_options(con: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """options 表 -> {小写 key: (原始 key, value)}（表不存在时返回空）。"""
    options: dict[str, tuple[str, str]] = {}
    try:
        for key, value in con.execute("SELECT key, value FROM options"):
            if key is None:
                continue
            origin = str(key).strip()
            if origin:
                options[origin.lower()] = (origin, "" if value is None else str(value))
    except sqlite3.Error:
        return {}
    return options


def _setup_version(con: sqlite3.Connection, tables: set[str]) -> str:
    """new-api 会把安装版本写进 setups 表；one-api 没有该表（版本编译在二进制里）。"""
    if "setups" not in tables:
        return ""
    try:
        row = con.execute("SELECT version FROM setups ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0]).strip() if row and row[0] else ""


def _schema_kind(con: sqlite3.Connection, tables: set[str]) -> tuple[str, str]:
    """无自述名时按库结构判种类，返回 (规范名, 来源)；判不出返回 ("", "")。"""
    cols = _columns(con, "channels")
    hit = next((c for c in _NEWAPI_CHANNEL_COLS if c in cols), "")
    if hit:
        return "New API", f"schema:channels.{hit}"
    hit = next((c for c in _ONEAPI_CHANNEL_COLS if c in cols), "")
    if hit:
        return "One API", f"schema:channels.{hit}"
    for _kind, markers, display in SCHEMA_KIND_MARKERS:
        marker = next((m for m in markers if m in tables), "")
        if marker:
            return display, f"schema:{marker}"
    return "", ""


def read_system_name(db_path: pathlib.Path) -> tuple[str, str]:
    """只读打开面板库并取自述名，返回 ``(system_name, source)``。

    读不到名字时返回 ``("", "")``；source 例：``options.system_name``、
    ``options.SystemName``、``schema:channels.settings (setups.version=v1.0.0-rc.52)``。
    """
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
    except sqlite3.Error:
        return "", ""
    try:
        tables = _table_names(con)
        options = _read_options(con)
        # 1) 自述名键（大小写不敏感；先 system_name，再 SystemName 及其它别名）
        for candidate in SYSTEM_NAME_KEYS:
            hit = options.get(candidate)
            if hit and _looks_like_name(hit[1], max_len=200):
                return hit[1].strip(), f"options.{hit[0]}"
        # 2) 兜底：options 里"值像名字且含 api"的行（name/title/brand 键优先）
        ranked = sorted(options.items(),
                        key=lambda kv: 0 if any(t in kv[0] for t in
                                                ("name", "title", "brand")) else 1)
        for _lowered, (origin, value) in ranked:
            if "api" in value.lower() and _looks_like_name(value):
                return value.strip(), f"options.{origin}"
        # 3) 兜底：库结构 + setups.version（new-api 专有）
        name, source = _schema_kind(con, tables)
        if name:
            version = _setup_version(con, tables)
            if version:
                source += f" (setups.version={version})"
            return name, source
        return "", ""
    except sqlite3.Error:
        return "", ""
    finally:
        con.close()


def guess_kind(db_path: pathlib.Path, system_name: str) -> str:
    kind = SYSTEM_NAME_KINDS.get(system_name.strip().lower(), "")
    if kind:
        return kind
    lowered = str(db_path).lower().replace("\\", "/")
    for name, candidate in (("new-api", "new-api"), ("one-api", "one-api"),
                            ("sub2api", "sub2api")):
        if f"/{name}/" in lowered or f"/{name}-data" in lowered:
            return candidate
    return ""


def find_db_files(roots: list[str], limit_mb: int = 512) -> list[pathlib.Path]:
    out: list[pathlib.Path] = []
    for root in roots:
        base = pathlib.Path(root)
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.db")):
            if not path.is_file():
                continue
            try:
                if path.stat().st_size > limit_mb * 1024 * 1024:
                    continue
            except OSError:
                continue
            out.append(path)
    return out


def _write_instance(store: Store, inst: dict[str, Any], meta: dict[str, Any]) -> None:
    """按 link() 的既有字段集回写实例（不动其它列的语义）。"""
    store.upsert_instance(kind=str(inst.get("kind") or "unknown"),
                          base_url=inst["base_url"],
                          title=inst.get("title", ""), version=inst.get("version", ""),
                          source=inst.get("source", "file"),
                          confidence=inst.get("confidence", 0.5),
                          evidence=inst.get("evidence", []), meta=meta)


def link(store: Store, roots: list[str], log=print) -> dict[str, Any]:
    instances = store.list_instances()
    report: dict[str, Any] = {"links": [], "skipped": [], "refreshed": [], "dbs": []}
    # 候选库：先判种类，同时记下每个库的名字/来源（供已关联实例补名用）
    candidates: dict[str, list[tuple[pathlib.Path, str, str]]] = {}
    names: dict[str, tuple[str, str]] = {}
    for db_path in find_db_files(roots):
        system_name, name_source = read_system_name(db_path)
        kind = guess_kind(db_path, system_name)
        report["dbs"].append({"path": str(db_path), "system_name": system_name,
                              "system_name_source": name_source, "kind": kind})
        names[str(db_path)] = (system_name, name_source)
        if kind:
            candidates.setdefault(kind, []).append((db_path, system_name, name_source))

    for inst in instances:
        kind = str(inst.get("kind") or "")
        meta = inst.get("meta") if isinstance(inst.get("meta"), dict) else {}
        linked_path = str(meta.get("db_path") or "")
        if linked_path:
            # 已关联：路径不动；仅当自述名为空时补写这一个非关键字段
            fresh, fresh_source = names.get(linked_path, ("", ""))
            if fresh and not str(meta.get("db_system_name") or "").strip():
                meta = dict(meta)
                meta["db_system_name"] = fresh
                meta["db_system_name_source"] = fresh_source
                _write_instance(store, inst, meta)
                report["refreshed"].append({"instance_id": inst.get("id"), "kind": kind,
                                            "db_path": linked_path,
                                            "system_name": fresh,
                                            "system_name_source": fresh_source})
                log(f"refreshed {kind} #{inst.get('id')} system_name -> {fresh!r} "
                    f"({fresh_source})")
            report["skipped"].append({"instance_id": inst.get("id"), "kind": kind,
                                      "reason": "already linked"})
            continue
        pool = candidates.get(kind) or []
        if not pool:
            report["skipped"].append({"instance_id": inst.get("id"), "kind": kind,
                                      "reason": "no database found"})
            continue
        if len(pool) > 1:
            report["skipped"].append({"instance_id": inst.get("id"), "kind": kind,
                                      "reason": f"ambiguous: {[str(p) for p, _, _ in pool]}"})
            continue
        db_path, system_name, name_source = pool[0]
        meta = dict(meta)
        meta["db_path"] = str(db_path)
        meta["db_system_name"] = system_name
        meta["db_system_name_source"] = name_source
        _write_instance(store, inst, meta)
        report["links"].append({"instance_id": inst.get("id"), "kind": kind,
                                "db_path": str(db_path), "system_name": system_name,
                                "system_name_source": name_source})
        log(f"linked {kind} #{inst.get('id')} -> {db_path} ({system_name!r} "
            f"from {name_source or 'path'})")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="关联面板 SQLite 到 ai-checker 实例")
    parser.add_argument("--root", action="append", default=[],
                        help="扫描根目录，可重复；缺省 /panels")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_config()
    cfg.ensure_dirs()
    store = Store(cfg)
    roots = args.root or ["/panels"]
    report = link(store, roots, log=(lambda *_a: None) if args.json else print)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"dbs={len(report['dbs'])} links={len(report['links'])} "
              f"refreshed={len(report['refreshed'])} skipped={len(report['skipped'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
