"""FastAPI application: JSON API + static single-page UI."""
from __future__ import annotations

import asyncio
import json
import pathlib
import time
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import Config, load_config
from ..store import Store
from ..engine.runner import Engine, risk_grade
from ..engine.scheduler import Scheduler

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"

cfg: Config = load_config()
store: Store = Store(cfg)
engine: Engine = Engine(cfg, store)
scheduler: Scheduler = Scheduler(cfg, store, engine)


def create_app() -> FastAPI:
    app = FastAPI(title="aichecker", version=__version__)

    # ------------------------------------------------------------ auth
    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        token = str(cfg.get("server", "api_token") or "")
        if token and request.url.path.startswith("/api/"):
            provided = ""
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                provided = auth[7:]
            if not provided:
                provided = request.query_params.get("token") or ""
            if provided != token:
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return await call_next(request)

    # ---------------------------------------------------------- startup
    @app.on_event("startup")
    async def _startup() -> None:
        cfg.ensure_dirs()
        if cfg.get("scheduling", "enabled", default=False):
            scheduler.start()

    # ------------------------------------------------------------ meta
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "time": time.time()}

    @app.get("/api/checks")
    async def list_checks() -> dict[str, Any]:
        from .. import checks as checks_pkg
        out = []
        for check_cls in checks_pkg.all_checks():
            check_cfg = cfg.get("checks", check_cls.check_id, default={}) or {}
            out.append({
                "check_id": check_cls.check_id,
                "title": check_cls.title,
                "category": check_cls.category,
                "description": check_cls.description,
                "default_suite": check_cls.default_suite,
                "enabled": bool(check_cfg.get("enabled", True)) if isinstance(check_cfg, dict) else True,
                "weight": float(check_cfg.get("weight", 1.0)) if isinstance(check_cfg, dict) else 1.0,
            })
        return {"checks": out, "default_suite": checks_pkg.default_suite()}

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return {"config": _masked_config(cfg.data), "path": str(cfg.path or "")}

    @app.put("/api/config")
    async def put_config(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        incoming = payload.get("config")
        if not isinstance(incoming, dict):
            raise HTTPException(400, "config object required")
        cfg.data = _deep_merge(cfg.data, incoming)
        cfg.save()
        return {"ok": True}

    # ------------------------------------------------------- discovery
    @app.post("/api/discovery/scan")
    async def discovery_scan(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        from ..discovery.scanner import discover_all
        extra_ports = payload.get("extra_ports")
        if isinstance(extra_ports, list):
            existing = set(cfg.get("discovery", "candidate_ports", default=[]) or [])
            extra = {int(p) for p in extra_ports if str(p).isdigit()}
            cfg.data.setdefault("discovery", {})["candidate_ports"] = sorted(existing | extra)
        report = await discover_all(cfg, store)
        return report

    @app.get("/api/instances")
    async def list_instances() -> dict[str, Any]:
        return {"instances": [_mask_instance(i) for i in store.list_instances()]}

    @app.delete("/api/instances/{instance_id}")
    async def delete_instance(instance_id: int) -> dict[str, Any]:
        store.delete_instance(instance_id)
        return {"ok": True}

    @app.post("/api/instances/{instance_id}/sync")
    async def sync_instance(instance_id: int, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Log into the panel and import channels/accounts."""
        instance = store.get_instance(instance_id)
        if not instance:
            raise HTTPException(404, "instance not found")
        from ..adapters import adapter_for
        creds = {
            "username": payload.get("username") or _meta(instance, "username") or "",
            "password": payload.get("password") or _meta(instance, "password") or "",
            "access_token": payload.get("access_token") or _meta(instance, "access_token") or "",
            "admin_key": payload.get("admin_key") or _meta(instance, "admin_key") or "",
        }
        meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
        adapter = adapter_for(instance["kind"], instance["base_url"], store=store,
                             instance_id=instance_id,
                             db_path=str(meta.get("db_path") or ""),
                             config_path=str(meta.get("config_path") or ""), **creds)
        imported: list[dict[str, Any]] = []
        error = ""
        async with adapter:
            try:
                channels = await adapter.list_channels()
                for channel in channels:
                    payload = channel.model_dump()
                    remote_id = str(payload.pop("remote_id", "") or "")
                    cid = store.upsert_channel(instance_id, remote_id, **payload)
                    imported.append({"channel_id": cid, "remote_id": remote_id,
                                     "name": channel.name, "models": channel.models})
                if creds["username"] or creds["access_token"]:
                    meta = dict(instance.get("meta") or {})
                    meta.update({k: v for k, v in creds.items() if v})
                    store.upsert_instance(instance["kind"], instance["base_url"],
                                          title=instance.get("title", ""),
                                          version=instance.get("version", ""),
                                          source=instance.get("source", "manual"),
                                          confidence=instance.get("confidence", 0),
                                          evidence=instance.get("evidence", []), meta=meta)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
        return {"ok": not error, "error": error, "imported": len(imported),
                "channels": imported[:200], "adapter": adapter.kind,
                "adapter_paths": getattr(adapter, "paths", {}),
                "last_error": getattr(adapter, "last_error", "")}

    async def _accounts_view(instance_id: int, payload: dict[str, Any] | None,
                             probeable_only: bool = False) -> dict[str, Any]:
        """Upstream accounts of a panel with credentials MASKED.

        ``probeable`` tells whether the account carries enough (base_url + a
        credential) for upstream-direct detection.
        """
        instance = store.get_instance(instance_id)
        if not instance:
            raise HTTPException(404, "instance not found")
        from ..probes.account_targets import (account_models,
                                              extract_upstream_credentials,
                                              mask_secret)
        adapter = _adapter_for_instance(instance, payload)
        async with adapter:
            try:
                accounts = await adapter.upstream_accounts()
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                        "accounts": [], "adapter": adapter.kind}
        out = []
        for account in accounts:
            creds = extract_upstream_credentials(account)
            entry = {
                "id": str(account.get("id") or ""),
                "name": account.get("name"),
                "platform": account.get("platform"),
                "type": account.get("type"),
                "status": account.get("status"),
                "base_url": creds["base_url"],
                "base_source": creds["base_source"],
                "key_source": creds["key_source"],
                "api_key_masked": mask_secret(creds["api_key"]),
                "probeable": not creds["missing"],
                "reason": creds["missing"],
                "models": account_models(account)[:20],
                "note": account.get("credential_note", ""),
            }
            if probeable_only and not entry["probeable"]:
                continue
            out.append(entry)
        return {"ok": True, "adapter": adapter.kind, "accounts": out,
                "total": len(out),
                "admin_surface": ("blocked_by_compliance_ack"
                                  if getattr(adapter, "compliance_required", False) else "ok"),
                "pg_lanes": getattr(adapter, "pg_used", {})}

    @app.get("/api/instances/{instance_id}/accounts")
    async def instance_accounts(instance_id: int, probeable_only: bool = False) -> dict[str, Any]:
        return await _accounts_view(instance_id, None, probeable_only)

    @app.post("/api/instances/{instance_id}/accounts")
    async def instance_accounts_post(instance_id: int,
                                     payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Same as GET but accepts ad-hoc panel credentials in the body
        (``admin_key`` / ``username``+``password`` / ``access_token``) for
        panels whose admin surface needs them."""
        return await _accounts_view(instance_id, payload,
                                    bool(payload.get("probeable_only")))

    @app.post("/api/instances/{instance_id}/accounts_targets")
    async def accounts_to_targets(instance_id: int,
                                  payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Read base_url + key from the panel's accounts and create DIRECT
        targets against the upstream endpoints (no panel-issued key needed)."""
        instance = store.get_instance(instance_id)
        if not instance:
            raise HTTPException(404, "instance not found")
        from ..engine.accounts import create_targets_from_accounts
        adapter = _adapter_for_instance(instance, payload)
        model = str(payload.get("model") or "")
        limit = int(payload.get("limit") or 50)
        do_run = bool(payload.get("run"))
        suite = payload.get("suite") if isinstance(payload.get("suite"), list) else None
        async with adapter:
            report = await create_targets_from_accounts(
                store, instance_id, adapter, model=model, limit=limit,
                run=do_run, engine=engine if do_run else None, suite=suite)
        return report

    @app.get("/api/instances/{instance_id}/channels")
    async def instance_channels(instance_id: int) -> dict[str, Any]:
        return {"channels": store.list_channels(instance_id)}

    @app.post("/api/instances/{instance_id}/adapter_call")
    async def adapter_call(instance_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Diagnostic passthrough: logs / pricing / balance / test."""
        instance = store.get_instance(instance_id)
        if not instance:
            raise HTTPException(404, "instance not found")
        from ..adapters import adapter_for
        creds = {
            "username": payload.get("username") or _meta(instance, "username") or "",
            "password": payload.get("password") or _meta(instance, "password") or "",
            "access_token": payload.get("access_token") or _meta(instance, "access_token") or "",
            "admin_key": payload.get("admin_key") or _meta(instance, "admin_key") or "",
        }
        meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
        adapter = adapter_for(instance["kind"], instance["base_url"], store=store,
                             instance_id=instance_id,
                             db_path=str(meta.get("db_path") or ""),
                             config_path=str(meta.get("config_path") or ""), **creds)
        action = str(payload.get("action") or "logs")
        async with adapter:
            try:
                if action == "logs":
                    return {"ok": True, "data": await adapter.recent_logs(
                        since_ts=float(payload.get("since_ts") or 0),
                        limit=int(payload.get("limit") or 100))}
                if action == "pricing":
                    return {"ok": True, "data": await adapter.pricing_snapshot()}
                if action == "balance":
                    return {"ok": True, "data": await adapter.balance_snapshot()}
                if action == "test_channel":
                    return {"ok": True, "data": await adapter.test_channel(
                        str(payload.get("channel_id") or ""))}
                if action == "channel_models":
                    return {"ok": True, "data": await adapter.fetch_channel_models(
                        str(payload.get("channel_id") or ""))}
                if action == "create_token":
                    return {"ok": True, "data": await adapter.create_test_token(
                        str(payload.get("name") or "aichecker-probe"))}
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": False, "error": f"unknown action {action}"}

    # --------------------------------------------------------- targets
    @app.get("/api/targets")
    async def list_targets() -> dict[str, Any]:
        return {"targets": [_mask_target(t) for t in store.list_targets()]}

    @app.post("/api/targets")
    async def create_target(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        required = ("base_url", "model")
        for field in required:
            if not payload.get(field):
                raise HTTPException(400, f"{field} is required")
        target_id = store.add_target(
            instance_id=payload.get("instance_id"),
            channel_id=payload.get("channel_id"),
            name=payload.get("name") or f"{payload.get('model')}@{payload.get('base_url')}",
            protocol=payload.get("protocol") or "openai_chat",
            base_url=payload["base_url"],
            api_key=payload.get("api_key") or "",
            model=payload["model"],
            headers=payload.get("headers") or {},
            declared_model=payload.get("declared_model") or payload["model"],
            declared_family=payload.get("declared_family") or "",
            declared_tier=payload.get("declared_tier") or "",
            enabled=payload.get("enabled", True),
            extra=payload.get("extra") or {},
        )
        return {"ok": True, "target_id": target_id}

    @app.post("/api/targets/bulk_from_instance")
    async def bulk_targets(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Create targets for channels/models of an instance in one call."""
        instance_id = int(payload.get("instance_id") or 0)
        instance = store.get_instance(instance_id)
        if not instance:
            raise HTTPException(404, "instance not found")
        model_filter: list[str] = [str(m) for m in (payload.get("models") or [])]
        channel_ids: list[int] = [int(c) for c in (payload.get("channel_ids") or [])]
        api_key = str(payload.get("api_key") or "")
        base_url = str(payload.get("base_url") or instance["base_url"])
        protocol = str(payload.get("protocol") or "openai_chat")
        max_per_channel = int(payload.get("max_models_per_channel") or 3)
        created = []
        for channel in store.list_channels(instance_id):
            if channel_ids and int(channel["id"]) not in channel_ids:
                continue
            models = [m for m in (channel.get("models") or []) if isinstance(m, str)]
            if model_filter:
                wanted = {m.lower() for m in model_filter}
                models = [m for m in models if m.lower() in wanted
                          or any(m.lower().startswith(w.split(":")[0]) for w in wanted)]
            for model in models[:max_per_channel]:
                target_id = store.add_target(
                    instance_id=instance_id, channel_id=int(channel["id"]),
                    name=f"{channel.get('name') or channel.get('remote_id')}:{model}",
                    protocol=protocol, base_url=base_url, api_key=api_key, model=model,
                    declared_model=model, extra={"channel_remote_id": channel.get("remote_id")},
                )
                created.append({"target_id": target_id, "model": model,
                                "channel": channel.get("name")})
        return {"ok": True, "created": created, "count": len(created)}

    @app.patch("/api/targets/{target_id}")
    async def update_target(target_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        store.update_target(target_id, **payload)
        return {"ok": True}

    @app.delete("/api/targets/{target_id}")
    async def delete_target(target_id: int) -> dict[str, Any]:
        store.delete_target(target_id)
        return {"ok": True}

    # ------------------------------------------------------------ runs
    @app.post("/api/targets/{target_id}/run")
    async def run_target(target_id: int, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        suite = payload.get("suite")
        if suite is not None and not isinstance(suite, list):
            raise HTTPException(400, "suite must be a list of check ids")
        adapter_creds = payload.get("adapter") if isinstance(payload.get("adapter"), dict) else {}
        overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else {}
        try:
            run_id = engine.start_run(int(target_id), suite, overrides, adapter_creds)
        except ValueError as exc:
            raise HTTPException(404, str(exc))
        return {"ok": True, "run_id": run_id}

    @app.post("/api/targets/{target_id}/capture_baseline")
    async def capture_baseline(target_id: int,
                              payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Sample the forced-choice distribution probes and store them as the
        reference baseline for this model.  Run this against an OFFICIAL
        endpoint; later channel runs compare against it (JS divergence)."""
        target = store.get_target(target_id)
        if not target:
            raise HTTPException(404, "target not found")
        from ..checks.base import Budget, CheckContext
        from ..checks.baseline import save_baseline, extract_value
        from ..engine.runner import _spec_from_row
        from ..probes.banks import load_bank
        from ..probes.client import ProbeClient
        from ..models import ChatMessage, ProbeRequest

        spec = _spec_from_row(target)
        samples_cap = int(payload.get("max_samples") or 60)
        model = str(payload.get("model") or spec.model)
        saved: list[dict[str, Any]] = []

        async with ProbeClient(spec, timeout_s=float(
                cfg.get("engine", "request_timeout_s") or 120)) as client:
            ctx = CheckContext(spec=spec, client=client, cfg=cfg, store=None,
                               budget=Budget(samples_cap * 4, 4_000_000))
            for probe in (load_bank("distribution").get("probes") or []):
                if not isinstance(probe, dict):
                    continue
                samples = min(int(probe.get("samples") or 40), samples_cap)
                counts: dict[str, int] = {}
                for _ in range(samples):
                    resp = await ctx.chat(ProbeRequest(
                        model=model,
                        messages=[ChatMessage(role="user",
                                              content=str(probe.get("prompt") or ""))],
                        temperature=float(probe.get("temperature") or 1.0),
                        max_tokens=int(probe.get("max_tokens") or 64),
                        purpose=f"baseline:{probe.get('id')}",
                    ), est_tokens=64)
                    if not resp.ok:
                        continue
                    value = extract_value(probe, (resp.text or "").strip())
                    counts[value] = counts.get(value, 0) + 1
                if not counts:
                    saved.append({"probe_id": probe.get("id"), "saved": False,
                                  "reason": "no successful samples"})
                    continue
                entry = save_baseline(str(probe.get("id")), model, counts,
                                      meta={"target_id": target_id,
                                            "endpoint": spec.base_url,
                                            "captured_at": time.time(),
                                            "note": str(payload.get("note") or "")})
                saved.append({"probe_id": probe.get("id"), "saved": True,
                              "n": entry["n"], "distinct": len(counts)})
        return {"ok": True, "model": model, "baselines": saved,
                "requests_used": ctx.used_requests}

    @app.get("/api/baselines")
    async def list_baselines() -> dict[str, Any]:
        from ..checks.baseline import load_baselines
        baselines = load_baselines()
        return {"baselines": [
            {"key": key, "probe_id": v.get("probe_id"), "model": v.get("model"),
             "n": v.get("n"), "distinct": len(v.get("counts") or {}),
             "meta": v.get("meta")}
            for key, v in baselines.items() if isinstance(v, dict)
        ]}

    @app.get("/api/runs")
    async def list_runs(limit: int = Query(100, ge=1, le=1000),
                        target_id: int | None = None) -> dict[str, Any]:
        runs = store.list_runs(limit=limit, target_id=target_id)
        for run in runs:
            run["risk_grade"] = _grade_of_run(run)
        return {"runs": runs}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: int) -> dict[str, Any]:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        results = store.list_results(run_id)
        findings = store.list_findings(run_id=run_id, limit=1000)
        probes = store.list_probe_records(run_id, limit=2000)
        target = store.get_target(int(run["target_id"])) if run.get("target_id") else None
        return {
            "run": run,
            "risk_grade": _grade_of_run(run),
            "target": _mask_target(target) if target else None,
            "results": results,
            "findings": findings,
            "probes": probes,
            "progress": engine.get_progress(run_id) or {"percent": run.get("progress") or 0},
        }

    @app.get("/api/runs/{run_id}/progress")
    async def run_progress(run_id: int) -> dict[str, Any]:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        progress = engine.get_progress(run_id) or {}
        return {"status": run.get("status"), "progress": run.get("progress") or 0,
                "current": progress.get("current", "")}

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: int) -> dict[str, Any]:
        ok = engine.cancel(run_id)
        if ok:
            store.update_run(run_id, status="canceled", finished_at=time.time())
        return {"ok": ok}

    @app.get("/api/runs/{run_id}/export", response_class=PlainTextResponse)
    async def export_run(run_id: int) -> str:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        payload = {
            "exported_at": time.time(),
            "tool": f"aichecker {__version__}",
            "run": run,
            "results": store.list_results(run_id),
            "findings": store.list_findings(run_id=run_id, limit=2000),
            "probes": store.list_probe_records(run_id, limit=5000),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)

    @app.get("/api/findings")
    async def list_findings(limit: int = 200, severity: str | None = None,
                            run_id: int | None = None) -> dict[str, Any]:
        return {"findings": store.list_findings(run_id=run_id, limit=limit,
                                                severity=severity)}

    # --------------------------------------------------------- profiles
    @app.get("/api/profiles")
    async def list_profiles() -> dict[str, Any]:
        return {"profiles": store.get_profiles()}

    # ------------------------------------------------------------ banks
    @app.get("/api/banks")
    async def list_banks() -> dict[str, Any]:
        from ..probes.banks import available_banks, bank_summary
        return {"banks": [bank_summary(name) for name in available_banks()]}

    @app.get("/api/banks/{name}")
    async def get_bank(name: str) -> dict[str, Any]:
        from ..probes.banks import load_bank, bank_summary
        return {"summary": bank_summary(name), "data": load_bank(name)}

    @app.put("/api/banks/{name}")
    async def put_bank(name: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from ..probes.banks import save_user_bank, bank_summary
        data = payload.get("data")
        if not isinstance(data, dict):
            raise HTTPException(400, "data object required")
        path = save_user_bank(name, data)
        return {"ok": True, "path": str(path), "summary": bank_summary(name)}

    # -------------------------------------------------------- schedules
    @app.get("/api/schedules")
    async def list_schedules() -> dict[str, Any]:
        return {"schedules": store.list_schedules()}

    @app.post("/api/schedules")
    async def create_schedule(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        target_ids = payload.get("target_ids") or []
        if not isinstance(target_ids, list) or not target_ids:
            raise HTTPException(400, "target_ids required")
        schedule_id = store.add_schedule(
            [int(t) for t in target_ids], list(payload.get("suite") or []),
            int(payload.get("interval_minutes") or 60))
        if not scheduler._task:
            scheduler.start()
        return {"ok": True, "schedule_id": schedule_id}

    @app.delete("/api/schedules/{schedule_id}")
    async def delete_schedule(schedule_id: int) -> dict[str, Any]:
        store.delete_schedule(schedule_id)
        return {"ok": True}

    # ----------------------------------------------------------- static
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(str(STATIC_DIR / "index.html"))

    return app


# --------------------------------------------------------------------------

def _adapter_for_instance(instance: dict[str, Any], payload: dict[str, Any] | None = None):
    """Build a panel adapter for one instance.

    Credentials resolve in order: request body (if any) -> instance meta.
    """
    from ..adapters import adapter_for
    payload = payload or {}
    meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
    creds = {
        "username": str(payload.get("username") or meta.get("username") or ""),
        "password": str(payload.get("password") or meta.get("password") or ""),
        "access_token": str(payload.get("access_token") or meta.get("access_token") or ""),
        "admin_key": str(payload.get("admin_key") or meta.get("admin_key") or ""),
    }
    return adapter_for(instance["kind"], instance["base_url"],
                       db_path=str(meta.get("db_path") or ""),
                       config_path=str(meta.get("config_path") or ""), **creds)

def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _meta(instance: dict[str, Any], key: str) -> Any:
    meta = instance.get("meta")
    if isinstance(meta, dict):
        return meta.get(key)
    return None


_SENSITIVE_INSTANCE_KEYS = {"password", "access_token", "username"}


def _mask_instance(instance: dict[str, Any]) -> dict[str, Any]:
    out = dict(instance)
    meta = out.get("meta")
    if isinstance(meta, dict):
        out["meta"] = {k: ("<set>" if k in _SENSITIVE_INSTANCE_KEYS and v else v)
                       for k, v in meta.items()}
    return out


def _mask_target(target: dict[str, Any] | None) -> dict[str, Any] | None:
    if not target:
        return None
    out = dict(target)
    key = str(out.get("api_key") or "")
    out["api_key_masked"] = (key[:4] + "..." + key[-4:]) if len(key) > 8 else ("*" * len(key))
    out.pop("api_key", None)
    out["has_api_key"] = bool(key)
    return out


def _masked_config(data: dict[str, Any]) -> dict[str, Any]:
    def scrub(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: ("<set>" if k in ("api_token", "api_key") and v else scrub(v))
                    for k, v in node.items()}
        return node
    return scrub(data)


def _grade_of_run(run: dict[str, Any]) -> str:
    summary = run.get("summary")
    if isinstance(summary, str):
        try:
            summary = json.loads(summary)
        except Exception:
            summary = {}
    summary = summary or {}
    status_text = summary.get("overall_status") or ""
    try:
        from ..models import CheckStatus
        status = CheckStatus(status_text) if status_text else None
    except Exception:
        status = None
    return risk_grade(status, summary.get("overall_score")) if status else ""


app = create_app()
