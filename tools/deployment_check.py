"""Backup and verify an existing deployment without printing credentials.

Run inside the aichecker container. Backup files stay under the data mount.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import sqlite3
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
if not (ROOT / "aichecker").is_dir():
    ROOT = pathlib.Path.cwd()
sys.path.insert(0, str(ROOT))

import httpx
from aichecker.config import load_config

TABLES = ("targets", "instances", "runs", "results", "findings", "schedules")


def snapshot(db_path):
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        counts = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in TABLES}
        rows = [dict(row) for row in db.execute("SELECT * FROM targets ORDER BY id")]
        targets = {str(row["id"]): hashlib.sha256(json.dumps(
            row, sort_keys=True, ensure_ascii=False).encode()).hexdigest() for row in rows}
    return {"counts": counts, "targets": targets}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", help="New directory for a consistent database/config backup")
    parser.add_argument("--verify", help="Manifest path from a previous backup")
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--expect-numeric", action="store_true")
    args = parser.parse_args()
    cfg = load_config()
    report = {"time": time.time()}
    if args.backup:
        destination = pathlib.Path(args.backup)
        destination.mkdir(parents=True, exist_ok=False, mode=0o700)
        backup_db = destination / "aichecker.db"
        with sqlite3.connect(cfg.db_path) as source, sqlite3.connect(backup_db) as target:
            source.backup(target)
        backup_db.chmod(0o600)
        if cfg.path and cfg.path.exists():
            shutil.copy2(cfg.path, destination / "config.yaml")
            (destination / "config.yaml").chmod(0o600)
        manifest = snapshot(backup_db)
        manifest["created_at"] = time.time()
        manifest_path = destination / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        report["backup"] = str(manifest_path)
        report["counts"] = manifest["counts"]
    if args.verify:
        before = json.loads(pathlib.Path(args.verify).read_text(encoding="utf-8"))
        after = snapshot(cfg.db_path)
        missing = [tid for tid in before["targets"] if tid not in after["targets"]]
        changed = [tid for tid, digest in before["targets"].items()
                   if tid in after["targets"] and after["targets"][tid] != digest]
        losses = {name: (count, after["counts"][name]) for name, count in before["counts"].items()
                  if after["counts"][name] < count}
        report["data_preserved"] = not (missing or changed or losses)
        report["missing_target_ids"] = missing
        report["changed_target_ids"] = changed
        report["record_losses"] = losses
        report["counts"] = after["counts"]
        if not report["data_preserved"]:
            print(json.dumps(report, ensure_ascii=False))
            return 1
    token = cfg.get("server", "api_token") or ""
    port = cfg.get("server", "port") or 8787
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=headers,
                      timeout=120, trust_env=False) as client:
        health = client.get("/api/health")
        health.raise_for_status()
        report["health"] = bool(health.json().get("ok"))
        if args.expect_numeric:
            catalog = client.get("/api/checks")
            catalog.raise_for_status()
            core = catalog.json()["default_suite"]
            report["default_suite"] = core
            if core != ["fingerprint", "injection", "token_audit", "cache", "billing", "iq"]:
                raise RuntimeError("Deployed image does not expose the core 6-check suite")
            presets = client.get("/api/presets")
            presets.raise_for_status()
        if args.scan:
            response = client.post("/api/discovery/scan", json={})
            response.raise_for_status()
            instances = response.json().get("instances", [])
            report["discovered"] = [{"kind": i.get("kind"), "base_url": i.get("base_url")}
                                    for i in instances]
            expected = {"new-api", "one-api", "sub2api"}
            found = {i.get("kind") for i in instances}
            report["all_panel_types_found"] = expected <= found
            if not report["all_panel_types_found"]:
                print(json.dumps(report, ensure_ascii=False))
                return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
