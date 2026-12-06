"""Container health check without exposing the configured API token."""
from __future__ import annotations

import pathlib
import sys
import urllib.request
import json

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from aichecker.config import load_config


def main() -> int:
    cfg = load_config()
    port = int(cfg.get("server", "port", default=8787))
    token = str(cfg.get("server", "api_token") or "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers=headers)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=5) as response:
            return 0 if json.load(response).get("ok") else 1
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
