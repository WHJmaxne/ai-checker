"""Live integration test against a real sub2api deployment (guokeai fork).

Provisions an `upstream`-type account pointing at the local mock upstream, mints
an API key, and verifies a relay round-trip through the panel.

    python tools/live_sub2api_provision.py --panel http://127.0.0.1:8080 \
        --email admin@aichecker.local --password '...' \
        --upstream http://host.docker.internal:9099

Prints the created API key so a detection run can be started with it.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


def call(base: str, path: str, method: str = "GET", body=None, token: str = "") -> dict:
    url = base.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8", "replace")
            return json.loads(text) if text.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        return {"_http_error": exc.code, "_detail": detail}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--panel", default="http://127.0.0.1:8080")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--upstream", default="http://host.docker.internal:9099")
    parser.add_argument("--models", default="gpt-4o-mini,gpt-4o,claude-sonnet-4-5")
    parser.add_argument("--account-name", default="aichecker-mock-upstream")
    parser.add_argument("--key-name", default="aichecker-live-test")
    args = parser.parse_args()

    print("1) admin login")
    login = call(args.panel, "/api/v1/auth/login", "POST",
                 {"email": args.email, "password": args.password})
    token = ""
    data = login.get("data") if isinstance(login.get("data"), dict) else login
    if isinstance(data, dict):
        token = str(data.get("token") or data.get("access_token") or "")
    print("   ->", "ok" if token else f"FAILED {json.dumps(login)[:300]}")
    if not token:
        return 2

    print("2) groups")
    groups = call(args.panel, "/api/v1/admin/groups/all", token=token)
    items = (groups.get("data") or {}).get("items") if isinstance(groups.get("data"), dict) \
        else groups.get("data")
    group_ids = [g["id"] for g in (items or []) if isinstance(g, dict)] or [1]
    print("   groups:", [(g.get("id"), g.get("name"), g.get("platform"))
                         for g in (items or []) if isinstance(g, dict)])

    print("3) create upstream account")
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    account = call(args.panel, "/api/v1/admin/accounts", "POST", {
        "name": args.account_name,
        "platform": "openai",
        "type": "upstream",
        "credentials": {
            "api_key": "sk-mock-upstream-key",
            "base_url": args.upstream,
            "api_protocol": "chat_completions",
        },
        "extra": {"models": models},
        "group_ids": group_ids,
        "concurrency": 5,
        "priority": 1,
    }, token=token)
    print("   ->", json.dumps(account, ensure_ascii=False)[:300])

    print("4) create API key")
    key_resp = call(args.panel, "/api/v1/keys", "POST",
                    {"name": args.key_name, "group_id": group_ids[0]}, token=token)
    key = ""
    kdata = key_resp.get("data") if isinstance(key_resp.get("data"), dict) else key_resp
    if isinstance(kdata, dict):
        key = str(kdata.get("key") or kdata.get("api_key") or "")
    print("   ->", f"key={key[:12]}…" if key else f"FAILED {json.dumps(key_resp)[:300]}")
    if not key:
        return 3

    print("5) relay round-trip through the panel")
    resp = call(args.panel, "/v1/chat/completions", "POST", {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
        "max_tokens": 16,
    }, token=key)
    text = ""
    if isinstance(resp.get("choices"), list) and resp["choices"]:
        text = str((resp["choices"][0].get("message") or {}).get("content") or "")
    print("   ->", json.dumps(resp, ensure_ascii=False)[:300])
    print("   usage:", resp.get("usage"))

    print("\nAPI_KEY=" + key)
    return 0 if text else 4


if __name__ == "__main__":
    sys.exit(main())
