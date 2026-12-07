"""Command line interface.

    aichecker scan
    aichecker run --base-url http://127.0.0.1:3000 --key sk-x --model gpt-4o-mini
    aichecker serve --port 8787
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from .config import Config, load_config
from .store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aichecker", description="AI 上游渠道检测")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="本地自动发现面板")
    p_scan.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="对单个端点运行检测")
    p_run.add_argument("--base-url", required=True)
    p_run.add_argument("--key", default=os.environ.get("AICHECKER_API_KEY", ""),
                       help="API key (or set AICHECKER_API_KEY to avoid shell history)")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--protocol", default="openai_chat",
                       choices=["openai_chat", "anthropic_messages"])
    p_run.add_argument("--suite", default="", help="逗号分隔的检测项，缺省=核心 5 项（指纹/注入/token/缓存/能力）")
    p_run.add_argument("--declared-tier", default="")
    p_run.add_argument("--max-requests", type=int, default=80)
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("--save-target", action="store_true")

    p_serve = sub.add_parser("serve", help="启动 Web 界面")
    p_serve.add_argument("--host", default="")
    p_serve.add_argument("--port", type=int, default=0)

    p_up = sub.add_parser("upstreams",
                          help="从面板账户/渠道直读 base_url+key，直接检测上游（无需面板 Key）")
    p_up.add_argument("--instance", type=int, required=True, help="实例 id（见 scan/targets 输出）")
    p_up.add_argument("--model", default="", help="指定模型（缺省用账户声明的第一个）")
    p_up.add_argument("--limit", type=int, default=50)
    p_up.add_argument("--run", action="store_true", help="建好目标后立即运行检测")
    p_up.add_argument("--suite", default="", help="配合 --run：逗号分隔检测项")
    p_up.add_argument("--json", action="store_true")

    p_targets = sub.add_parser("targets", help="列出已保存目标")
    p_targets.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    cfg = load_config()
    cfg.ensure_dirs()
    store = Store(cfg)

    if args.cmd == "scan":
        from .discovery.scanner import discover_all
        report = asyncio.run(discover_all(cfg, store))
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"发现实例 {len(report['instances'])} 个，数据库 {len(report['databases'])} 个")
            for inst in report["instances"]:
                print(f"  {inst.get('kind'):12s} {inst.get('base_url'):40s} "
                      f"conf={inst.get('confidence')}")
        return 0

    if args.cmd == "run":
        from .engine.runner import Engine
        temp_dir = None
        run_cfg, run_store = cfg, store
        if not args.save_target:
            # One-off audits must not leave the upstream key in the user's
            # persistent SQLite database. --save-target is the explicit opt-in.
            temp_dir = tempfile.TemporaryDirectory(prefix="aichecker-cli-")
            run_data = deepcopy(cfg.data)
            storage = run_data.setdefault("storage", {})
            storage["db_path"] = str(Path(temp_dir.name) / "audit.db")
            storage["evidence_dir"] = str(Path(temp_dir.name) / "evidence")
            run_cfg = Config(run_data)
            run_cfg.ensure_dirs()
            run_store = Store(run_cfg)
        try:
            target_id = run_store.add_target(
                name=f"cli:{args.model}", protocol=args.protocol, base_url=args.base_url,
                api_key=args.key, model=args.model, declared_model=args.model,
                declared_tier=args.declared_tier, enabled=True)
            engine = Engine(run_cfg, run_store)
            suite = [c.strip() for c in args.suite.split(",") if c.strip()] or None

            async def _run() -> dict[str, Any]:
                run_id = await engine.run_and_wait(
                    target_id, suite, {"max_requests": args.max_requests},
                    timeout_s=7200)
                from .engine.reporting import public_run, public_report
                results = run_store.list_results(run_id)
                report = public_run(run_store.get_run(run_id), results)
                payload = {
                    "run": report,
                    "results": report["summary"]["checks"],
                    "findings": public_report(run_store.list_findings(run_id=run_id, limit=200)),
                }
                return payload

            payload = asyncio.run(_run())
        finally:
            if temp_dir is not None:
                temp_dir.cleanup()
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            run = payload["run"] or {}
            summary = run.get("summary") or {}
            if isinstance(summary, str):
                summary = json.loads(summary)
            print(f"\n运行 #{run.get('id')} 状态={run.get('status')} "
                  f"结论={summary.get('conclusion') or summary.get('overall_status')}")
            for result in payload["results"]:
                display = result.get("display") or {}
                value = display.get("value")
                unit = display.get("unit") or ""
                metric = (str(display["value_text"]) if display.get("value_text")
                          else "未测" if value is None
                          else f"{'≈' if display.get('estimated') else ''}{value}{unit}")
                print(f"  [{result['status']:12s}] {display.get('label') or result['title']} "
                      f"{metric} — {display.get('detail') or result['summary'][:180]}")
                for row in display.get("rows", []):
                    item = row.get("value")
                    print(f"      {row.get('label', '')}：{'未测' if item is None else item}{row.get('unit') or ''}")
            for finding in payload["findings"]:
                print(f"  ! {finding['severity']:8s} {finding['title']}")
        if not args.save_target:
            store.delete_target(target_id)
        return 0

    if args.cmd == "serve":
        import uvicorn
        host = args.host or cfg.get("server", "host", default="127.0.0.1")
        port = args.port or int(cfg.get("server", "port", default=8787))
        uvicorn.run("aichecker.web.app:app", host=host, port=port,
                    root_path=cfg.base_path)
        return 0

    if args.cmd == "upstreams":
        from .adapters import adapter_for
        from .engine import Engine
        from .engine.accounts import create_targets_from_accounts

        instance = store.get_instance(args.instance)
        if not instance:
            print(f"实例 #{args.instance} 不存在", file=sys.stderr)
            return 2
        meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
        adapter = adapter_for(instance.get("kind", "unknown"), instance["base_url"],
                              db_path=str(meta.get("db_path") or ""),
                              config_path=str(meta.get("config_path") or ""))
        engine = Engine(cfg, store) if args.run else None
        suite = [s.strip() for s in args.suite.split(",") if s.strip()] or None

        async def _go():
            async with adapter:
                report = await create_targets_from_accounts(
                    store, args.instance, adapter, model=args.model, limit=args.limit,
                    run=False, engine=None, suite=suite)
            if args.run and engine is not None:
                report["run_ids"] = []
                for item in report.get("created", []):
                    run_id = await engine.run_and_wait(item["target_id"], suite, timeout_s=7200)
                    report["run_ids"].append(run_id)
            return report

        report = asyncio.run(_go())
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"实例 #{args.instance} {instance['kind']} 账户 {report.get('accounts_total', 0)} 个")
            for item in report.get("created", []):
                print(f"  + target #{item['target_id']} {item['name']} "
                      f"{item['base_url']} [{item['protocol']}] key={item['api_key_masked']}")
            for item in report.get("skipped", []):
                print(f"  - 跳过 {item['name']!r}: {item['reason']}")
            if report.get("hint"):
                print("  ! " + report["hint"])
            if report.get("run_ids"):
                print(f"  检测已结束: {report['run_ids']}（Web 查看分项结论与证据）")
        return 0

    if args.cmd == "targets":
        targets = store.list_targets()
        if args.json:
            print(json.dumps(targets, ensure_ascii=False, indent=2, default=str))
        else:
            for t in targets:
                print(f"#{t['id']:3d} {t['model']:30s} {t['base_url']:40s} "
                      f"{t['protocol']}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
