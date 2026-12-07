#!/usr/bin/env python
"""Launcher.

    python run.py                # http://127.0.0.1:8787
    python run.py --port 9000 --host 0.0.0.0
    python run.py --scan         # one-shot discovery on start
"""
from __future__ import annotations

import argparse
import sys


def main() -> None:
    parser = argparse.ArgumentParser(description="aichecker server")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument("--scan", action="store_true",
                        help="run discovery once before serving")
    args = parser.parse_args()

    from aichecker.config import load_config
    cfg = load_config()
    cfg.ensure_dirs()

    host = args.host or cfg.get("server", "host", default="127.0.0.1")
    port = args.port or int(cfg.get("server", "port", default=8787))

    if args.scan:
        import asyncio
        from aichecker.discovery.scanner import discover_all
        from aichecker.store import Store

        def _progress(msg: str, pct: float) -> None:
            print(f"[discovery {pct*100:5.1f}%] {msg}")

        report = asyncio.run(discover_all(cfg, Store(cfg), _progress))
        print(f"instances: {len(report['instances'])}, "
              f"databases: {len(report['databases'])}, files: {len(report['files'])}")
        for inst in report["instances"]:
            print(f"  - {inst.get('kind')} @ {inst.get('base_url')} "
                  f"(conf {inst.get('confidence')})")

    import uvicorn
    print(f"aichecker UI: http://{host}:{port}{cfg.base_path}")
    # root_path 由服务器层传入（FastAPI 的构造器参数已弃用）：反代剥掉前缀后，
    # 应用自己看到的仍是 /api/...，但生成的链接会带上部署前缀。
    uvicorn.run("aichecker.web.app:app", host=host, port=port,
                reload=args.reload, root_path=cfg.base_path)


if __name__ == "__main__":
    sys.exit(main())
