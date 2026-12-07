"""Live detection run against the running sub2api panel.

    python tools/live_detection_run.py --target-key sk-... [--suite a,b,c]

Uses instance #1 from discovery (with its linked config/DSN). Prints each
check's verdict, the findings, and the adapter's read-only panel-side evidence
(usage_logs / ops_error_logs); it does not run a billing reconciliation check.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

sys.path.insert(0, ".")

from aichecker.config import load_config           # noqa: E402
from aichecker.engine.runner import Engine         # noqa: E402
from aichecker.store import Store                  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--panel", default="http://127.0.0.1:8080")
    parser.add_argument("--target-key", required=True)
    parser.add_argument("--model", default="gpt-4o-mini")
    parser.add_argument("--tier", default="mid")
    parser.add_argument("--suite", default="injection,token_audit,cache")
    parser.add_argument("--max-requests", type=int, default=80)
    args = parser.parse_args()

    cfg = load_config()
    store = Store(cfg)
    engine = Engine(cfg, store)
    instances = store.list_instances()
    if not instances:
        print("no instance discovered yet — run `python -m aichecker.cli scan` first")
        return 2
    instance = instances[0]
    print(f"instance #{instance['id']} {instance['kind']} {instance['base_url']} "
          f"(config={bool((instance.get('meta') or {}).get('config_path'))})")

    target_id = store.add_target(
        name=f"live:{args.model}@{args.panel}", protocol="openai_chat",
        base_url=args.panel, api_key=args.target_key, model=args.model,
        declared_model=args.model, declared_tier=args.tier,
        instance_id=instance["id"], channel_id=None)
    suite = [s.strip() for s in args.suite.split(",") if s.strip()]

    run_id = asyncio.run(engine.run_and_wait(
        target_id, suite, {"max_requests": args.max_requests}, None, timeout_s=900))
    from aichecker.engine.reporting import public_run
    run = public_run(store.get_run(run_id), store.list_results(run_id))
    summary = run["summary"]
    print(f"\nrun #{run_id} status={run['status']} "
          f"overall={summary.get('overall_status')} "
          f"requests={run['requests_used']}")

    print("\nchecks:")
    for result in sorted(summary["checks"], key=lambda r: r["check_id"]):
        display = result.get("display") or {}
        print(f"  [{result['status']:12s}] {result['check_id']:20s} "
              f"{display.get('value_text') or ''} {(result['summary'] or '')[:100]}")
        metrics = result.get("metrics") or {}
        for key in ("declared_multiplier", "multiplier_comparison",
                    "log_self_consistency", "pricing", "panel_logs"):
            if key in metrics:
                print(f"        {key}: {json.dumps(metrics[key], ensure_ascii=False)[:260]}")

    findings = store.list_findings(run_id=run_id, limit=50)
    print(f"\nfindings ({len(findings)}):")
    for finding in findings:
        print(f"  ! {finding['severity']:8s} {finding['title']}: "
              f"{(finding['detail'] or '')[:150]}")

    print("\nprobe ledger (first 8):")
    for record in store.list_probe_records(run_id, limit=8):
        print(f"  {record['purpose'][:34]:34s} http={record['http_status']} "
              f"ok={record['ok']} err={str(record['error'])[:60]}")

    # panel-side view: did the panel log these attempts?
    try:
        from aichecker.adapters.sub2api import _pg_error_summary, _pg_usage_logs, Sub2ApiAdapter
        adapter = Sub2ApiAdapter(args.panel, config_path=str(
            (instance.get("meta") or {}).get("config_path") or ""))
        dsn = adapter.pg_dsn
        print(f"\npanel-side (dsn host={dsn.split('@')[-1] if dsn else 'n/a'}):")
        print("  usage_logs:", len(_pg_usage_logs(dsn, 0, 20)), "row(s)")
        errs = _pg_error_summary(dsn, 0, limit=5)
        print("  ops_error_logs:", json.dumps(errs, ensure_ascii=False)[:400])
    except Exception as exc:
        print("panel-side read failed:", f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
