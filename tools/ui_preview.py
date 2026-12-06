"""Run an isolated UI preview backed only by a local simulated upstream.

    python tools/ui_preview.py --port 8788 --mock-port 9099

Uses a temporary database and never reads config.yaml or existing targets.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import os
import pathlib
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))


def seed_pagination(store, mock_url: str, count: int) -> None:
    """Local-only records for clicking through pagination without paid probes."""
    now = time.time()
    for index in range(1, count + 1):
        instance_id = store.upsert_instance(
            "new-api", f"{mock_url}/preview-{index}", title=f"分页实例 {index:03d}")
        target_id = store.add_target(
            name=f"分页目标 {index:03d}", protocol="openai_chat",
            base_url=mock_url, api_key="sk-local-test-only", model="gpt-4o-mini",
            enabled=False, instance_id=instance_id,
            extra={"source": "local-preview", "account_type": "apikey"})
        run_id = store.create_run(target_id, ["cache"], {})
        metrics = {"protocol": "openai_chat", "round_count": 2,
                   "first_read_round": 2, "continuity": "confirmed",
                   "rounds": [{"round": 1, "ok": True, "prompt_tokens": 2000,
                               "cache_read_tokens": 0},
                              {"round": 2, "ok": True, "prompt_tokens": 2020,
                               "cache_read_tokens": 1900}]}
        store.add_result(run_id, "cache", "缓存注入检测", "pass", None, 0.5,
                         "本地分页样例，未发送请求。", metrics, 1)
        result = store.list_results(run_id)[0]
        store.update_run(run_id, status="done", progress=1, started_at=now,
                         finished_at=now, summary={"status": "done",
                         "overall_status": "pass", "checks": [result]})
        for item in range(1, count + 1):
            store.upsert_channel(instance_id, str(item), name=f"分页渠道 {item:03d}",
                                 base_url=mock_url, models=["gpt-4o-mini"], status="1")
            store.add_probe_record(run_id=run_id, target_id=target_id,
                                   purpose=f"preview:{item:03d}", ok=True,
                                   protocol="openai_chat", model="gpt-4o-mini",
                                   endpoint=mock_url, http_status=200,
                                   reported_prompt=20, reported_completion=2)
            store.add_finding(run_id, target_id, instance_id, "cache", "info",
                              "preview", f"分页样例 {item:03d}", "仅本地测试数据。", {})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--mock-port", type=int, default=9099)
    parser.add_argument("--mode", default="healthy")
    parser.add_argument("--pagination-fixtures", type=int, default=0,
                        help="seed N local rows per list for pagination testing (max 100)")
    args = parser.parse_args()

    import uvicorn
    import mock_upstream
    from aichecker import config

    with tempfile.TemporaryDirectory(prefix="aichecker-preview-") as directory:
        adapters = pathlib.Path(directory) / "adapters"
        adapters.mkdir()
        os.environ["AICHECKER_ADAPTERS_DIR"] = str(adapters)
        data = deepcopy(config.DEFAULTS)
        data["storage"] = {"db_path": str(pathlib.Path(directory) / "preview.db"),
                           "evidence_dir": str(pathlib.Path(directory) / "evidence")}
        data["scheduling"]["enabled"] = False
        data["discovery"]["enabled"] = False
        config._CACHED = config.Config(data, pathlib.Path(directory) / "config.yaml")
        from importlib import import_module
        web = import_module("aichecker.web.app")
        web.store.add_target(name="本地模拟 · 核心检测", protocol="openai_chat",
                             base_url=f"http://127.0.0.1:{args.mock_port}",
                             api_key="sk-local-test-only", model="gpt-4o-mini",
                             declared_model="gpt-4o-mini", enabled=False,
                             extra={"source": "local-preview"})
        if args.pagination_fixtures:
            seed_pagination(web.store, f"http://127.0.0.1:{args.mock_port}",
                            min(100, max(1, args.pagination_fixtures)))
        mock_upstream.set_mode(args.mode)
        mock_server = uvicorn.Server(uvicorn.Config(mock_upstream.app, host="127.0.0.1",
                                                    port=args.mock_port, log_level="warning"))
        thread = threading.Thread(target=mock_server.run, daemon=True)
        thread.start()
        for _ in range(100):
            if mock_server.started:
                break
            time.sleep(0.05)
        if not mock_server.started:
            raise RuntimeError("Local mock did not start")
        print(f"Isolated preview: http://127.0.0.1:{args.port}", flush=True)
        print("Temporary data only; no live upstream credentials or automatic schedules.", flush=True)
        try:
            uvicorn.run(web.app, host="127.0.0.1", port=args.port, log_level="warning")
        finally:
            mock_server.should_exit = True
            thread.join(timeout=5)


if __name__ == "__main__":
    main()
