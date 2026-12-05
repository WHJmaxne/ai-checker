"""Live verification of the adapter + data plane against the running panel.

Usage:
    python tools/live_sub2api_checks.py --panel http://127.0.0.1:8080 \
        --key sk-... --dsn postgresql://... [--acks]

Checks (all read-only):
  1. data plane:  /v1/models, /v1/messages/count_tokens, /v1/chat/completions
  2. key billing: /v1/sub2api/billing?include=group
  3. admin HTTP:  /api/v1/admin/groups/all, /admin/usage, /admin/accounts
  4. PostgreSQL:  accounts / usage_logs / ops_error_logs via the adapter readers
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.error
import urllib.request

sys.path.insert(0, ".")


def raw(base: str, path: str, method: str = "GET", body=None,
        key: str = "", token: str = "") -> tuple[int, str]:
    url = base.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def show(title: str, status: int, text: str, limit: int = 420) -> None:
    print(f"\n### {title} -> HTTP {status}")
    print("   ", text[:limit].replace("\n", " "))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--panel", default="http://127.0.0.1:8080")
    parser.add_argument("--key", required=True)
    parser.add_argument("--dsn", default="")
    parser.add_argument("--token", default="", help="admin JWT (optional)")
    args = parser.parse_args()

    print("=" * 70)
    print("1) DATA PLANE (as a customer key sees it)")
    for path, body in (
        ("/v1/models", None),
        ("/v1/messages/count_tokens",
         {"model": "claude-sonnet-4-5",
          "messages": [{"role": "user", "content": "hello world"}]}),
        ("/v1/chat/completions",
         {"model": "gpt-4o-mini", "max_tokens": 16,
          "messages": [{"role": "user", "content": "Reply with the single word: ok"}]}),
    ):
        status, text = raw(args.panel, path, "POST" if body else "GET", body,
                           key=args.key)
        show(path, status, text)

    print("\n" + "=" * 70)
    print("2) KEY BILLING (pricing source used by the adapter)")
    status, text = raw(args.panel, "/v1/sub2api/billing?include=group", key=args.key)
    show("/v1/sub2api/billing?include=group", status, text)

    if args.token:
        print("\n" + "=" * 70)
        print("3) ADMIN HTTP READS")
        for path in ("/api/v1/admin/groups/all", "/api/v1/admin/usage?page=1&page_size=5",
                     "/api/v1/admin/accounts?page=1&page_size=5",
                     "/api/v1/admin/compliance"):
            status, text = raw(args.panel, path, token=args.token)
            show(path, status, text)

    if args.dsn:
        print("\n" + "=" * 70)
        print("4) POSTGRESQL READS (adapter, schema-aware)")
        from aichecker.adapters.sub2api import (_pg_accounts, _pg_error_summary,
                                               _pg_scalar, _pg_usage_logs)
        print("   accounts:", json.dumps(_pg_accounts(args.dsn), ensure_ascii=False)[:400])
        logs = _pg_usage_logs(args.dsn, 0, 5)
        print(f"   usage_logs: {len(logs)} row(s)")
        for row in logs[:3]:
            print("     ", {k: row[k] for k in
                            ("created_at", "model", "quota", "prompt_tokens",
                             "completion_tokens", "cached_tokens", "ratios")})
        print("   errors:", json.dumps(_pg_error_summary(args.dsn, 0),
                                       ensure_ascii=False)[:400])
        print("   users(quota):", _pg_scalar(
            args.dsn, "SELECT quota FROM users ORDER BY id LIMIT 1"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
