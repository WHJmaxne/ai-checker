"""Scripted end-to-end demo / verification against a running aichecker server.

Prereqs:
    python tests/mock_upstream.py --port 9099 --mode inject      (in another shell)
    python run.py --port 8787

Usage:
    python tools/demo_flow.py --server http://127.0.0.1:8787 --mock-port 9099 \
        --username root --password 123456 --key sk-test

It performs: discovery scan -> instance sync (channels) -> bulk target
creation -> run suite -> print verdict.  Exit code is non-zero if the run
did not complete or produced no results.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

TOKEN = ""


def call(server: str, path: str, method: str = "GET", body: dict | None = None) -> dict:
    url = server.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {TOKEN}"} if TOKEN else {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path} -> HTTP {exc.code}: {exc.read()[:300]!r}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", default="http://127.0.0.1:8787")
    parser.add_argument("--mock-port", type=int, default=9099)
    parser.add_argument("--username", default="root")
    parser.add_argument("--password", default="123456")
    parser.add_argument("--key", default="sk-test")
    parser.add_argument("--model", default="gpt-4o-mini")
    parser.add_argument("--suite", default="injection,token_audit,identity,consistency")
    parser.add_argument("--token", default="")
    args = parser.parse_args()
    global TOKEN
    TOKEN = args.token

    print("1) 健康检查")
    print("   ", call(args.server, "/api/health"))

    print(f"2) 扫描发现（附加端口 {args.mock_port}）")
    report = call(args.server, "/api/discovery/scan", "POST",
                  {"extra_ports": [args.mock_port]})
    hits = [i for i in report["instances"]
            if f":{args.mock_port}" in str(i.get("base_url", ""))]
    print(f"    命中 {len(hits)} 个实例：{[(h['kind'], h['base_url'], h['confidence']) for h in hits]}")
    if not hits:
        print("    !! 未发现 mock 实例（确认 mock_upstream 已在运行）")
        return 2

    instances = call(args.server, "/api/instances")["instances"]
    target_instance = None
    for inst in instances:
        if f":{args.mock_port}" in inst["base_url"]:
            target_instance = inst
            break
    if not target_instance:
        print("    !! 实例未入库")
        return 2
    instance_id = target_instance["id"]

    print("3) 同步渠道（程序化登录 + 拉取渠道）")
    sync = call(args.server, f"/api/instances/{instance_id}/sync", "POST",
                {"username": args.username, "password": args.password})
    print(f"    adapter={sync.get('adapter')} imported={sync.get('imported')} error={sync.get('error')}")
    channels = call(args.server, f"/api/instances/{instance_id}/channels")["channels"]
    for channel in channels:
        print(f"    - #{channel['id']} {channel['name']} models={channel['models'][:4]}")

    print("4) 批量创建检测目标")
    bulk = call(args.server, "/api/targets/bulk_from_instance", "POST", {
        "instance_id": instance_id, "api_key": args.key, "protocol": "openai_chat",
        "models": [args.model], "max_models_per_channel": 1,
        "base_url": f"http://127.0.0.1:{args.mock_port}",
    })
    print(f"    创建 {bulk['count']} 个目标")
    if not bulk["count"]:
        # Panel not readable (no admin credentials / no DB) — the data plane can
        # still be audited; create a manual target exactly like the UI does.
        print("    面板不可读（缺凭据或无数据库），改用手工目标直连数据面")
        target = call(args.server, "/api/targets", "POST", {
            "name": f"manual:{args.model}@{args.mock_port}",
            "protocol": "openai_chat",
            "base_url": f"http://127.0.0.1:{args.mock_port}",
            "api_key": args.key, "model": args.model,
            "declared_model": args.model,
            "extra": {"note": "demo fallback target"},
        })
        target_id = target["target_id"]
    else:
        target_id = bulk["created"][0]["target_id"]

    print("5) 运行检测套件")
    suite = [s.strip() for s in args.suite.split(",") if s.strip()]
    run = call(args.server, f"/api/targets/{target_id}/run", "POST",
               {"suite": suite, "overrides": {"max_requests": 700}})
    run_id = run["run_id"]
    for _ in range(300):
        progress = call(args.server, f"/api/runs/{run_id}/progress")
        if progress["status"] in ("done", "failed", "canceled"):
            break
        time.sleep(1.0)
    detail = call(args.server, f"/api/runs/{run_id}")
    summary = detail["run"].get("summary") or {}
    if isinstance(summary, str):
        summary = json.loads(summary)
    print(f"    运行 #{run_id} 状态={detail['run']['status']} "
          f"结论={summary.get('overall_status')} 等级={detail.get('risk_grade')} "
          f"分数={summary.get('overall_score')}")

    print("6) 检测项结果")
    for result in detail["results"]:
        print(f"    [{result['status']:12s}] {result['title']}: {(result['summary'] or '')[:110]}")

    print(f"7) 发现 {len(detail['findings'])} 条")
    for finding in detail["findings"][:10]:
        print(f"    ! {finding['severity']:8s} {finding['title']}: "
              f"{(finding['detail'] or '')[:110]}")

    print(f"8) 导出：curl -s '{args.server}/api/runs/{run_id}/export' > run_{run_id}.json")
    return 0 if detail["results"] else 3


if __name__ == "__main__":
    sys.exit(main())
