"""FastAPI application: JSON API + static single-page UI."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import pathlib
import secrets
import socket
import sys
import tempfile
import time
from copy import deepcopy
from typing import Any
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import Config, load_config
from ..store import Store
from ..engine.runner import Engine
from ..engine.presets import DEFAULT_SUITE, get_presets
from ..engine.reporting import public_run, public_result, public_report, public_finding
from ..engine.chanshui import chanshui_report
from ..engine.scheduler import Scheduler
from .pagination import requested as pagination_requested, resolve as resolve_page, slice_page, with_metadata

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"

cfg: Config = load_config()
store: Store = Store(cfg)
engine: Engine = Engine(cfg, store)
scheduler: Scheduler = Scheduler(cfg, store, engine)


def _public_findings(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Annotate obsolete cache findings without deleting history or changing pages."""
    cache_results: dict[int, dict[str, Any] | None] = {}
    output = []
    for row in rows:
        run_id = row.get("run_id")
        if row.get("check_id") == "cache" and isinstance(run_id, int):
            if run_id not in cache_results:
                raw = next((result for result in reversed(store.list_results(run_id))
                            if result.get("check_id") == "cache"), None)
                cache_results[run_id] = public_result(raw) if raw is not None else None
            output.append(public_finding(row, cache_results[run_id]))
        else:
            output.append(public_finding(row))
    return output


def _audit(message: str) -> None:
    """启停等状态变更留痕（只写 stderr，不落库、绝不包含凭据）。

    没有审计记录时，事后无法判断"谁在什么时候停用了哪些目标"——这类误操作会
    把巡检悄悄停掉（调度随即暂停），所以启停变更必须留下一行可检索的记录。
    """
    print(f"[audit] {time.strftime('%Y-%m-%d %H:%M:%S')} {message}",
          file=sys.stderr, flush=True)


_PUBLIC_SECTION_ORDER = (
    # Core sections first: the reference public audit runs them by default.
    "fingerprint", "injection", "token_audit", "cache", "iq",
    "token_inflation", "tools", "web", "knowledge",
    "thinking", "deepseek_official", "kimi_kvv", "vision",
)
_PUBLIC_JOB_TTL = 24 * 60 * 60
_PUBLIC_IP_RATE = 60


def _open_sealed_json(raw: bytes, private_key: Any) -> dict[str, Any]:
    """Open the RSA-OAEP-256 + AES-256-GCM envelope used by the reference API."""
    if len(raw) > 96 * 1024:
        raise ValueError("request body too large")
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("sealed JSON request required") from exc
    if not isinstance(envelope, dict) or set(envelope) != {"v", "ek", "iv", "ct"} or envelope.get("v") != 1:
        raise ValueError("invalid sealed request envelope")
    try:
        encrypted_key = base64.b64decode(envelope["ek"], validate=True)
        nonce = base64.b64decode(envelope["iv"], validate=True)
        ciphertext = base64.b64decode(envelope["ct"], validate=True)
        if len(nonce) != 12:
            raise ValueError("invalid nonce")
        aes_key = private_key.decrypt(
            encrypted_key,
            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),
                        algorithm=hashes.SHA256(), label=None),
        )
        if len(aes_key) != 32:
            raise ValueError("invalid content key")
        plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, None)
        if len(plaintext) > 64 * 1024:
            raise ValueError("decrypted request too large")
        payload = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid or expired sealed request") from exc
    if not isinstance(payload, dict):
        raise ValueError("request must be a JSON object")
    return payload


def _normalize_public_base_url(value: Any) -> tuple[str, Any]:
    from urllib.parse import urlsplit, urlunsplit

    if not isinstance(value, str):
        raise ValueError("base_url must be a URL")
    value = value.strip().rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("base_url must be HTTP(S), without userinfo/query/fragment")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("invalid URL port")
    path = parsed.path.rstrip("/")
    for suffix in ("/chat/completions", "/messages", "/responses", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)].rstrip("/")
            break
    if not path.endswith("/v1"):
        path += "/v1"
    normalized = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    return normalized, parsed


async def _require_public_destination(parsed: Any) -> list[str]:
    """Reject local/private destinations before an unauthenticated audit can probe them."""
    host = str(parsed.hostname or "").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("private/local gateway destinations are not allowed")
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                         type=socket.SOCK_STREAM)
        addresses = []
        for record in records:
            try:
                addresses.append(ipaddress.ip_address(record[4][0].split("%", 1)[0]))
            except ValueError:
                continue
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("gateway must resolve only to public global-unicast addresses")
    return [str(address) for address in addresses]


def _public_sections(value: Any, model: str, protocol: str) -> tuple[list[str], list[dict[str, str]]]:
    if value is None or value == "" or value == "all":
        requested = list(_PUBLIC_SECTION_ORDER)
    elif isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        if "all" in value:
            if value != ["all"]:
                raise ValueError("sections 'all' cannot be combined with other sections")
            requested = list(_PUBLIC_SECTION_ORDER)
        else:
            unknown = [item for item in value if item not in _PUBLIC_SECTION_ORDER]
            if unknown:
                raise ValueError(f"unknown section: {unknown[0]}")
            requested = [item for item in _PUBLIC_SECTION_ORDER if item in set(value)]
    else:
        raise ValueError("sections must be 'all' or a non-empty section array")
    if not requested:
        raise ValueError("at least one section is required")

    lower_model = model.casefold()
    unqualified = lower_model.rsplit("/", 1)[-1]
    skips: list[dict[str, str]] = []
    selected: list[str] = []
    for section in requested:
        reason = None
        if section == "thinking" and not (unqualified.startswith("claude-") or protocol == "anthropic"):
            reason = "thinking checks require a Claude/Anthropic model"
        elif section == "deepseek_official" and not unqualified.startswith("deepseek"):
            reason = "DeepSeek compatibility checks require a DeepSeek model"
        elif section == "kimi_kvv" and not (unqualified.startswith("kimi")
                or unqualified.startswith("moonshot-") or unqualified.startswith("moonshot.")):
            reason = "Kimi KVV checks require a Kimi/Moonshot model"
        if reason:
            skips.append({"id": section, "reason": reason})
        else:
            selected.append(section)
    if not selected:
        raise ValueError("no applicable sections selected")
    return selected, skips


def _decode_public_payload(raw: bytes, private_key: Any) -> dict[str, Any]:
    if len(raw) > 96 * 1024:
        raise ValueError("request JSON too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("request JSON invalid") from exc
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    envelope_fields = {"v", "ek", "iv", "ct"}
    if envelope_fields.isdisjoint(payload):
        return payload
    if (set(payload) != envelope_fields or type(payload.get("v")) is not int
            or payload.get("v") != 1):
        raise ValueError("invalid sealed request envelope")
    try:
        encrypted_key = base64.b64decode(payload["ek"], validate=True)
        nonce = base64.b64decode(payload["iv"], validate=True)
        ciphertext = base64.b64decode(payload["ct"], validate=True)
        if len(nonce) != 12:
            raise ValueError("invalid nonce")
        aes_key = private_key.decrypt(
            encrypted_key,
            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),
                        algorithm=hashes.SHA256(), label=None),
        )
        if len(aes_key) != 32:
            raise ValueError("invalid AES key")
        plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, None)
        if len(plaintext) > 64 * 1024:
            raise ValueError("decrypted request too large")
        decoded = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise ValueError("sealed request could not be opened") from exc
    if not isinstance(decoded, dict):
        raise ValueError("decrypted request must be an object")
    return decoded


def _public_probe_status(status: str) -> str:
    if status in {"error", "failed"}:
        return "error"
    if status in {"queued", "running", "cancelled", "canceled"}:
        return status
    return "done"


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.ensure_dirs()
        if engine.store is store:
            engine.recover_interrupted_runs()
        if cfg.get("scheduling", "enabled", default=False):
            scheduler.start()
        try:
            yield
        finally:
            for task in tuple(public_background):
                task.cancel()
            if public_background:
                await asyncio.gather(*tuple(public_background), return_exceptions=True)
            await scheduler.stop()
            if engine.store is store:
                await engine.shutdown()

    app = FastAPI(title="aichecker", version=__version__, lifespan=lifespan)
    public_sealer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_tasks: dict[str, dict[str, Any]] = {}
    public_hits: dict[str, float] = {}
    public_background: set[asyncio.Task] = set()
    public_workers = asyncio.Semaphore(4)
    public_counts = {"total": 0, "today": 0, "day": time.strftime("%Y-%m-%d")}

    async def execute_public_audit(audit_id: str, payload: dict[str, Any],
                                   base_url: str, protocol: str, suite: list[str],
                                   pinned_ips: list[str]) -> None:
        job = public_tasks.get(audit_id)
        if job is None:
            return
        async with public_workers:
            job["status"] = "running"
            temporary = tempfile.TemporaryDirectory(prefix="aichecker-public-")
            engine_instance = None
            try:
                run_data = deepcopy(cfg.data)
                engine_options = run_data.setdefault("engine", {})
                timeout = int(payload.get("timeout") or 360)
                engine_options["request_timeout_s"] = timeout
                engine_options["stream_timeout_s"] = timeout
                storage = run_data.setdefault("storage", {})
                storage["db_path"] = str(pathlib.Path(temporary.name) / "audit.db")
                storage["evidence_dir"] = str(pathlib.Path(temporary.name) / "evidence")
                run_config = Config(run_data)
                run_config.ensure_dirs()
                run_store = Store(run_config)
                target_id = run_store.add_target(
                    name=f"public:{payload['model']}",
                    protocol=protocol,
                    base_url=base_url,
                    api_key=payload["api_key"],
                    model=payload["model"],
                    declared_model=payload["model"],
                    enabled=True,
                    extra={"public_audit": True, "no_redirects": True,
                           "public_dns_ips": pinned_ips},
                )
                engine_instance = Engine(run_config, run_store)
                run_id = await engine_instance.run_and_wait(
                    target_id, suite,
                    {"max_requests": 80,
                     "check_timeout_s": min(3600, max(300, timeout * 10))},
                    timeout_s=min(7200.0, max(600.0, timeout * max(1, len(suite)))),
                )
                run_row = run_store.get_run(run_id) or {}
                results = run_store.list_results(run_id)
                probe_rows = []
                for result in results:
                    check_id = str(result.get("check_id") or "")
                    if check_id == "iq":
                        metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
                        for item in metrics.get("items", []):
                            if not isinstance(item, dict):
                                continue
                            state = item.get("state")
                            probe_rows.append({
                                "id": item.get("id"), "name": item.get("id"),
                                "status": "error" if state == "missing" else "done",
                                "ms": item.get("duration_ms") or 0,
                                **({"error": str(item.get("reason"))[:300]}
                                   if item.get("reason") else {}),
                            })
                        continue
                    if result.get("status") == "skipped":
                        continue
                    probe_rows.append({
                        "id": check_id, "name": result.get("title") or check_id,
                        "status": "error" if result.get("status") == "error" else "done",
                        "ms": result.get("duration_ms") or 0,
                        **({"error": str(result.get("error"))[:300]}
                           if result.get("error") else {}),
                    })
                target_row = run_store.get_target(target_id) or {}
                projection = chanshui_report(run_row, results, [], target_row)
                job.update({
                    "status": "partial" if run_row.get("status") in {"failed", "partial"}
                    else "done",
                    "model": payload["model"],
                    "probes": probe_rows,
                    "verdict": projection.get("verdict", {}),
                    "finished_at": int(time.time()),
                    "error": None,
                })
            except asyncio.CancelledError:
                job["status"] = "cancelled"
                job["finished_at"] = int(time.time())
                raise
            except Exception as exc:
                # Never retain exception text that might contain a URL or credential.
                job.update({"status": "partial", "finished_at": int(time.time()),
                            "error": f"audit failed ({type(exc).__name__})"})
            finally:
                if engine_instance is not None:
                    try:
                        await engine_instance.shutdown()
                    except Exception:
                        pass
                temporary.cleanup()

    def cleanup_public_tasks() -> None:
        now = int(time.time())
        for task_id, job in list(public_tasks.items()):
            if job.get("expires_at", 0) <= now and job.get("status") not in {"queued", "running"}:
                public_tasks.pop(task_id, None)
        for host, seen in list(public_hits.items()):
            if time.time() - seen >= 60:
                public_hits.pop(host, None)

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

    # ------------------------------------------------------------ meta
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "time": time.time()}

    @app.get("/api/seal")
    async def public_seal_key() -> dict[str, str]:
        public_key = public_sealer.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"alg": "RSA-OAEP-256+A256GCM",
                "spki": base64.b64encode(public_key).decode("ascii")}

    @app.get("/api/v1")
    async def public_api_index() -> dict[str, Any]:
        cleanup_public_tasks()
        today = time.strftime("%Y-%m-%d")
        if public_counts["day"] != today:
            public_counts.update({"day": today, "today": 0})
        return {
            "name": "aichecker", "version": __version__,
            "public_audits": public_counts["total"], "today_audits": public_counts["today"],
            "rate_limit": {"limit": 1, "window_seconds": 60,
                           "scope": "client_ip", "counts": "POST /api/v1/audits"},
            "sections": list(_PUBLIC_SECTION_ORDER), "docs": "/docs",
            "openapi": "/api/v1/openapi.json", "history": False,
            "retention": "24h memory, dropped on restart",
        }

    @app.get("/api/v1/openapi.json")
    async def public_api_openapi() -> dict[str, Any]:
        return {
            "openapi": "3.1.0",
            "info": {"title": "aichecker public-compatible audit API", "version": "v1"},
            "servers": [{"url": "/"}],
            "paths": {
                "/api/v1/audits": {"post": {
                    "summary": "Create an audit",
                    "requestBody": {"required": True, "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/AuditRequest"}}}},
                    "responses": {
                        "202": {"description": "Audit queued", "content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/AuditAccepted"}}}},
                        "400": {"description": "Invalid request"},
                        "429": {"description": "Rate or queue limit", "headers": {
                            "Retry-After": {"schema": {"type": "integer"}}}},
                    },
                }},
                "/api/v1/audits/{id}": {"get": {
                    "summary": "Poll an audit",
                    "parameters": [{"name": "id", "in": "path", "required": True,
                                    "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Audit status/report",
                                            "content": {"application/json": {
                                                "schema": {"$ref": "#/components/schemas/AuditReport"}}}},
                                   "404": {"description": "Not found/expired"}},
                }},
                "/api/seal": {"get": {
                    "summary": "Get request encryption public key",
                    "responses": {"200": {"description": "RSA public key for optional sealed JSON"}},
                }},
            },
            "components": {"schemas": {
                "AuditRequest": {"type": "object", "required": ["base_url", "api_key", "model"],
                    "properties": {
                        "base_url": {"type": "string", "format": "uri"},
                        "api_key": {"type": "string", "maxLength": 4096},
                        "model": {"type": "string", "maxLength": 256},
                        "protocol": {"type": "string", "enum": ["auto", "chat", "anthropic", "openai"]},
                        "timeout": {"type": "integer", "minimum": 10, "maximum": 600, "default": 360},
                        "sections": {"oneOf": [{"type": "string", "enum": ["all"]},
                                      {"type": "array", "items": {"type": "string", "enum": list(_PUBLIC_SECTION_ORDER)}}]},
                    }},
                "AuditAccepted": {"type": "object", "required": ["id", "status", "sections", "poll_url", "expires_at"],
                    "properties": {"id": {"type": "string"}, "status": {"type": "string"},
                                   "sections": {"type": "array", "items": {"type": "string"}},
                                   "skipped": {"type": "array"}, "poll_url": {"type": "string"},
                                   "expires_at": {"type": "integer"}}},
                "AuditReport": {"type": "object", "required": ["id", "status", "model", "created_at", "expires_at", "probes", "verdict"],
                    "properties": {"id": {"type": "string"}, "status": {"type": "string", "enum": ["queued", "running", "done", "partial", "cancelled"]},
                                   "model": {"type": "string"}, "created_at": {"type": "string", "format": "date-time"},
                                   "expires_at": {"type": "integer"}, "probes": {"type": "array"}, "verdict": {"type": "object"}}},
            }},
            "x-sections": list(_PUBLIC_SECTION_ORDER),
        }

    @app.post("/api/v1/audits", status_code=202)
    async def public_create_audit(request: Request) -> JSONResponse:
        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return JSONResponse({"error": "request must be application/json"}, status_code=415)
        origin = request.headers.get("origin")
        if origin:
            try:
                origin_host = urlsplit(origin).netloc
            except ValueError:
                origin_host = ""
            if not origin_host or origin_host != request.headers.get("host", ""):
                return JSONResponse({"error": "cross-origin requests are not accepted"}, status_code=403)
        raw = bytearray()
        try:
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 96 * 1024:
                    return JSONResponse({"error": "request JSON too large"}, status_code=400)
        except Exception:
            return JSONResponse({"error": "request JSON invalid"}, status_code=400)
        try:
            payload = _decode_public_payload(bytes(raw), public_sealer)
            allowed = {"base_url", "api_key", "model", "protocol", "timeout", "sections"}
            unknown = set(payload) - allowed
            if unknown:
                raise ValueError(f"unknown field: {sorted(unknown)[0]}")
            base_url, parsed = _normalize_public_base_url(payload.get("base_url"))
            api_key = payload.get("api_key")
            model = payload.get("model")
            if not isinstance(api_key, str) or not api_key.strip() or len(api_key.encode("utf-8")) > 4096:
                raise ValueError("please provide a valid API key")
            if (not isinstance(model, str) or not model.strip()
                    or len(model.encode("utf-8")) > 256
                    or any(char in model for char in "\r\n\t")):
                raise ValueError("please provide a valid model name")
            model = model.strip()
            protocol_name = payload.get("protocol") or "auto"
            if protocol_name not in {"auto", "chat", "anthropic", "openai"}:
                raise ValueError("invalid protocol")
            timeout = payload.get("timeout", 360)
            if isinstance(timeout, bool) or not isinstance(timeout, int) or not 10 <= timeout <= 600:
                raise ValueError("timeout must be between 10 and 600 seconds")
            selected, skipped = _public_sections(payload.get("sections"), model, protocol_name)
            pinned_ips = await _require_public_destination(parsed)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (OSError, socket.gaierror):
            return JSONResponse({"error": "gateway host could not be safely resolved"}, status_code=400)

        client_ip = request.client.host if request.client else "unknown"
        cleanup_public_tasks()
        now = time.time()
        last = public_hits.get(client_ip)
        if last is not None and now - last < _PUBLIC_IP_RATE:
            retry = max(1, int(_PUBLIC_IP_RATE - (now - last) + 0.999))
            return JSONResponse({"error": "public audits are limited to one per minute",
                                 "retry_after": retry}, status_code=429,
                                headers={"Retry-After": str(retry)})
        if len(public_hits) >= 8192 and client_ip not in public_hits:
            return JSONResponse({"error": "public audit rate-limit capacity reached",
                                 "retry_after": 60}, status_code=429,
                                headers={"Retry-After": "60"})
        active = sum(job.get("status") in {"queued", "running"}
                     for job in public_tasks.values())
        if active >= 32:
            return JSONResponse({"error": "public audit queue is full"}, status_code=429,
                                headers={"Retry-After": "5"})

        audit_id = secrets.token_hex(16)
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        expires_at = int(now) + _PUBLIC_JOB_TTL
        from .. import checks as checks_pkg
        check_classes = {check.check_id: check for check in checks_pkg.all_checks()}
        probes = [{"id": section, "name": getattr(check_classes.get(section), "title", section),
                   "status": "queued", "ms": 0} for section in selected]
        public_tasks[audit_id] = {
            "id": audit_id, "status": "queued", "model": model,
            "created_at": created_at, "expires_at": expires_at,
            "probes": probes, "verdict": {}, "_skipped": skipped,
        }
        public_hits[client_ip] = now
        today = time.strftime("%Y-%m-%d")
        if public_counts["day"] != today:
            public_counts.update({"day": today, "today": 0})
        public_counts["total"] += 1
        public_counts["today"] += 1
        protocol = ("anthropic_messages" if protocol_name == "anthropic"
                    or protocol_name == "auto" and "claude" in model.casefold()
                    else "openai_chat")
        task = asyncio.create_task(execute_public_audit(
            audit_id, {**payload, "api_key": api_key.strip(), "model": model,
                      "timeout": timeout}, base_url, protocol, selected, pinned_ips))
        public_background.add(task)
        task.add_done_callback(public_background.discard)
        return JSONResponse({
            "id": audit_id, "status": "queued", "sections": selected,
            "skipped": skipped, "poll_url": f"/api/v1/audits/{audit_id}",
            "expires_at": expires_at,
        }, status_code=202)

    @app.get("/api/v1/audits/{audit_id}")
    async def public_get_audit(audit_id: str) -> JSONResponse:
        cleanup_public_tasks()
        job = public_tasks.get(audit_id)
        if job is None:
            return JSONResponse({"error": "audit not found or expired"}, status_code=404)
        return JSONResponse({key: value for key, value in job.items() if not key.startswith("_")})

    @app.get("/api/checks")
    async def list_checks(page: int | None = Query(None, ge=1),
                          page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        from .. import checks as checks_pkg
        out = []
        for check_cls in checks_pkg.all_checks():
            check_cfg = cfg.get("checks", check_cls.check_id, default={}) or {}
            out.append({
                "check_id": check_cls.check_id,
                "title": check_cls.title,
                "category": check_cls.category,
                "description": check_cls.description,
                "default_suite": check_cls.check_id in DEFAULT_SUITE,
                "enabled": bool(check_cfg.get("enabled", True)) if isinstance(check_cfg, dict) else True,
            })
        payload: dict[str, Any] = {"checks": out, "default_suite": list(DEFAULT_SUITE)}
        if pagination_requested(page, page_size):
            paging = resolve_page(page, page_size, len(out))
            payload["checks"] = slice_page(out, paging)
            return with_metadata(payload, paging)
        return payload

    @app.get("/api/presets")
    async def list_presets() -> dict[str, Any]:
        return {"presets": get_presets(), "default": "core"}

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return {"config": _masked_config(cfg.data), "path": str(cfg.path or "")}

    @app.put("/api/config")
    async def put_config(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        incoming = payload.get("config")
        if not isinstance(incoming, dict):
            raise HTTPException(400, "config object required")
        incoming = _preserve_masked(incoming, cfg.data)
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
    async def list_instances(page: int | None = Query(None, ge=1),
                             page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not pagination_requested(page, page_size):
            return {"instances": [_mask_instance(i) for i in store.list_instances()]}
        paging = resolve_page(page, page_size, store.count_instances())
        payload = {"instances": [
            _mask_instance(i) for i in store.list_instances(
                limit=paging.page_size, offset=paging.offset)
        ]}
        return with_metadata(payload, paging)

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
                             probeable_only: bool = False,
                             page: int | None = None,
                             page_size: int | None = None) -> dict[str, Any]:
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
                error_payload: dict[str, Any] = {
                    "ok": False, "error": f"{type(exc).__name__}: {exc}",
                    "accounts": [], "adapter": adapter.kind,
                }
                if pagination_requested(page, page_size):
                    return with_metadata(error_payload, resolve_page(page, page_size, 0))
                return error_payload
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
        total = len(out)
        payload_out: dict[str, Any] = {
            "ok": True, "adapter": adapter.kind,
            "accounts": out,
            "total": total,
            "admin_surface": ("blocked_by_compliance_ack"
                              if getattr(adapter, "compliance_required", False) else "ok"),
            "pg_lanes": getattr(adapter, "pg_used", {}),
        }
        if pagination_requested(page, page_size):
            paging = resolve_page(page, page_size, total)
            payload_out["accounts"] = slice_page(out, paging)
            return with_metadata(payload_out, paging)
        return payload_out

    @app.get("/api/instances/{instance_id}/accounts")
    async def instance_accounts(instance_id: int, probeable_only: bool = False,
                                page: int | None = Query(None, ge=1),
                                page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        return await _accounts_view(instance_id, None, probeable_only, page, page_size)

    @app.post("/api/instances/{instance_id}/accounts")
    async def instance_accounts_post(instance_id: int,
                                     payload: dict[str, Any] = Body(default={}),
                                     page: int | None = Query(None, ge=1),
                                     page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        """Same as GET but accepts ad-hoc panel credentials in the body
        (``admin_key`` / ``username``+``password`` / ``access_token``) for
        panels whose admin surface needs them."""
        return await _accounts_view(instance_id, payload,
                                    bool(payload.get("probeable_only")),
                                    page, page_size)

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
    async def instance_channels(instance_id: int,
                                 page: int | None = Query(None, ge=1),
                                 page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not pagination_requested(page, page_size):
            return {"channels": store.list_channels(instance_id)}
        paging = resolve_page(page, page_size, store.count_channels(instance_id))
        payload = {"channels": store.list_channels(
            instance_id, limit=paging.page_size, offset=paging.offset)}
        return with_metadata(payload, paging)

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
    async def list_targets(instance_id: int | None = None,
                           account_type: str | None = None,
                           account: str | None = None,
                           enabled: bool | None = None,
                           q: str | None = None,
                           source: str | None = None,
                           page: int | None = Query(None, ge=1),
                           page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        """List targets with combinable filters (实例 / 账号类型 / 账号 / 状态 / 来源 / 关键字).

        ``facets`` carries the dropdown values that actually occur; it is
        computed over ALL targets (not the filtered subset) so that picking one
        value never hides the others.  ``total`` / ``enabled_count`` describe
        the filtered result the caller is looking at.
        """
        try:
            filters = _clean_target_filters({
                "instance_id": instance_id, "account_type": account_type,
                "account": account, "enabled": enabled, "q": q, "source": source,
            })
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        all_targets = store.list_targets()
        matched = _select_targets(all_targets, filters)
        try:
            instances = store.list_instances()
        except Exception:
            instances = []
        total = len(matched)
        paging = (resolve_page(page, page_size, total)
                  if pagination_requested(page, page_size) else None)
        visible = slice_page(matched, paging) if paging else matched
        payload = {
            "targets": [_mask_target(t) for t in visible],
            "facets": _target_facets(all_targets, instances),
            "total": total,
            "enabled_count": sum(1 for t in matched if _target_enabled(t)),
            "filters": filters,
        }
        return with_metadata(payload, paging) if paging else payload

    @app.post("/api/targets")
    async def create_target(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _validate_target_fields(payload, creating=True)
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

    @app.post("/api/targets/bulk_toggle")
    async def bulk_toggle_targets(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """人工启停：一次启用/停用一批目标的自动检测。

        作用范围二选一：
        * ``target_ids``—— 只作用于显式勾选的这些 id；
        * ``filters``   —— 作用于筛选命中的每个目标；**filters 为空时拒绝**（400），
          避免一次误点停用整张表。

        只写 ``enabled`` 一个字段，幂等（重复调用结果相同）。``updated`` 是本次
        设置的目标数，``changed`` 是其中状态真正发生变化的目标数。
        """
        if "enabled" not in payload:
            raise HTTPException(400, "enabled 必须为 true/false")
        try:
            enabled = _coerce_enabled(payload.get("enabled"))
        except ValueError as exc:
            raise HTTPException(400, str(exc))

        raw_ids = payload.get("target_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            raise HTTPException(400, "target_ids 必须是数组")
        explicit_ids: list[int] = []
        for value in raw_ids or []:
            try:
                explicit_ids.append(int(str(value).strip()))
            except (TypeError, ValueError):
                raise HTTPException(400, f"target_ids 必须是整数：{value!r}")

        raw_filters = payload.get("filters")
        if raw_filters is not None and not isinstance(raw_filters, dict):
            raise HTTPException(400, "filters 必须是对象")
        try:
            filters = _clean_target_filters(raw_filters)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

        all_targets = store.list_targets()
        if explicit_ids:
            wanted = set(explicit_ids)
            scoped = [t for t in all_targets if int(t.get("id") or 0) in wanted]
        else:
            if not filters:
                raise HTTPException(
                    400, "filters 为空：批量启停必须给出 target_ids 或至少一个筛选条件"
                         "（可用键：instance_id / account_type / account / q / source / "
                         "enabled；防止误操作全表）")
            scoped = _select_targets(all_targets, filters)

        changed = 0
        for target in scoped:
            if _target_enabled(target) == enabled:
                continue
            store.update_target(int(target["id"]), enabled=enabled)
            changed += 1
        target_ids = sorted(int(t["id"]) for t in scoped)
        shown = target_ids[:20]
        _audit(f"bulk_toggle enabled={enabled} changed={changed}/{len(target_ids)} "
               f"ids={shown}{'...' if len(target_ids) > len(shown) else ''} "
               f"filters={filters or {'target_ids': shown}}")
        return {"ok": True, "updated": len(target_ids), "changed": changed,
                "enabled": enabled, "target_ids": target_ids,
                "filters": filters}

    @app.patch("/api/targets/{target_id}")
    async def update_target(target_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Partial update with an explicit whitelist.

        非白名单字段返回 400（而不是被悄悄丢弃，让 UI 误以为保存成功）；
        ``enabled`` 接受 bool / 0 / 1；返回更新后的目标（凭据已脱敏）。
        """
        unknown = sorted(set(payload) - set(_TARGET_PATCH_FIELDS))
        if unknown:
            raise HTTPException(400, f"不支持的字段：{', '.join(unknown)}")
        before = store.get_target(target_id)
        if not before:
            raise HTTPException(404, "target not found")
        fields = dict(payload)
        for key in ("headers", "extra"):
            if isinstance(fields.get(key), dict):
                fields[key] = _preserve_masked(fields[key], _as_dict(before.get(key)))
        _validate_target_fields(fields)
        if "enabled" in fields:
            try:
                fields["enabled"] = _coerce_enabled(fields["enabled"])
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        for key in ("headers", "extra"):
            if key in fields and not isinstance(fields[key], dict):
                raise HTTPException(400, f"{key} 必须是 JSON 对象")
        for key in ("name", "protocol", "model", "base_url", "api_key",
                    "declared_model", "declared_family", "declared_tier"):
            if key in fields and fields[key] is not None and not isinstance(fields[key], str):
                raise HTTPException(400, f"{key} 必须是字符串")
        if fields.get("api_key") is None:
            fields.pop("api_key", None)
        # store.update_target 不认识 targets 表的这两列（实例/渠道关联），
        # 这里直接落库，避免"接口收下了但没写进去"。
        direct: dict[str, Any] = {}
        for key in _TARGET_DIRECT_COLUMNS:
            if key not in fields:
                continue
            value = fields.pop(key)
            if value in (None, ""):
                direct[key] = None
                continue
            try:
                direct[key] = int(str(value).strip())
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} 必须是整数或 null")
        if fields:
            store.update_target(target_id, **fields)
        if direct:
            sets = ", ".join(f"{k}=?" for k in direct)
            store.execute(f"UPDATE targets SET {sets} WHERE id=?",
                          (*direct.values(), target_id))
        touched = sorted(set(fields) | set(direct))
        if "enabled" in fields and int(before.get("enabled") or 0) != int(fields["enabled"]):
            _audit(f"target #{target_id} enabled {int(before.get('enabled') or 0)} -> "
                   f"{int(fields['enabled'])} model={before.get('model')!r} "
                   f"base_url={before.get('base_url')!r} (fields={touched})")
        elif touched:
            _audit(f"target #{target_id} updated fields={touched} (enabled unchanged="
                   f"{int(before.get('enabled') or 0)})")
        return {"ok": True, "target": _mask_target(store.get_target(target_id))}

    @app.delete("/api/targets/{target_id}")
    async def delete_target(target_id: int) -> dict[str, Any]:
        store.delete_target(target_id)
        return {"ok": True}

    # ------------------------------------------------------------ runs
    @app.post("/api/targets/{target_id}/run")
    async def run_target(target_id: int, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        if not store.get_target(target_id):
            raise HTTPException(404, "target not found")
        suite, overrides = _run_options(payload)
        adapter_creds = payload.get("adapter") if isinstance(payload.get("adapter"), dict) else {}
        try:
            run_id = engine.start_run(int(target_id), suite, overrides, adapter_creds)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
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
    async def list_baselines(page: int | None = Query(None, ge=1),
                             page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        from ..checks.baseline import load_baselines
        baselines = load_baselines()
        items = [
            {"key": key, "probe_id": v.get("probe_id"), "model": v.get("model"),
             "n": v.get("n"), "distinct": len(v.get("counts") or {}),
             "meta": v.get("meta")}
            for key, v in baselines.items() if isinstance(v, dict)
        ]
        payload: dict[str, Any] = {"baselines": items}
        if pagination_requested(page, page_size):
            paging = resolve_page(page, page_size, len(items))
            payload["baselines"] = slice_page(items, paging)
            return with_metadata(payload, paging)
        return payload

    @app.get("/api/runs")
    async def list_runs(limit: int = Query(100, ge=1, le=1000),
                        target_id: int | None = None,
                        page: int | None = Query(None, ge=1),
                        page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not pagination_requested(page, page_size):
            runs = store.list_runs(limit=limit, target_id=target_id)
            return {"runs": [public_run(run) for run in runs]}
        paging = resolve_page(page, page_size, store.count_runs(target_id=target_id))
        runs = store.list_runs(limit=paging.page_size, offset=paging.offset,
                               target_id=target_id)
        payload = {"runs": [public_run(run) for run in runs]}
        return with_metadata(payload, paging)

    def run_artifact(run_id: int, artifact_id: int) -> dict[str, Any]:
        if not store.get_run(run_id):
            raise HTTPException(404, "run not found")
        artifact = store.get_artifact(run_id, "pelican", artifact_id)
        if artifact is None:
            raise HTTPException(404, "artifact not found")
        return {
            **artifact,
            "media_type": artifact["content_type"],
            "filename": f"pelican-run-{run_id}-{artifact_id}.html",
        }

    @app.get("/api/runs/{run_id}/artifacts/{artifact_id}")
    async def get_run_artifact(run_id: int, artifact_id: int) -> JSONResponse:
        artifact = run_artifact(run_id, artifact_id)
        # Source is deliberately not passed through report redaction, which
        # would change the generated program. This endpoint shares API auth.
        return JSONResponse({"artifact": artifact}, headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/runs/{run_id}/artifacts/{artifact_id}/download")
    async def download_run_artifact(run_id: int, artifact_id: int) -> Response:
        artifact = run_artifact(run_id, artifact_id)
        # Never serve model-generated HTML as an executable same-origin page.
        return Response(artifact["content"].encode("utf-8"),
                        media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{artifact["filename"]}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })

    @app.get("/api/runs/{run_id}/probes")
    async def get_run_probes(run_id: int,
                             page: int | None = Query(None, ge=1),
                             page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not store.get_run(run_id):
            raise HTTPException(404, "run not found")
        total = store.count_probe_records(run_id)
        paging = resolve_page(page, page_size, total)
        payload = {"probes": public_report(store.list_probe_records(
            run_id, limit=paging.page_size, offset=paging.offset))}
        return with_metadata(payload, paging)

    @app.get("/api/runs/{run_id}/findings")
    async def get_run_findings(run_id: int,
                               page: int | None = Query(None, ge=1),
                               page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not store.get_run(run_id):
            raise HTTPException(404, "run not found")
        total = store.count_findings(run_id=run_id)
        paging = resolve_page(page, page_size, total)
        payload = {"findings": _public_findings(store.list_findings(
            run_id=run_id, limit=paging.page_size, offset=paging.offset))}
        return with_metadata(payload, paging)

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: int,
                      include_records: bool = Query(True)) -> dict[str, Any]:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        # Results remain complete: the UI has few result rows and paginates
        # those locally.  The record collections have dedicated page APIs.
        results = store.list_results(run_id)
        findings_total = store.count_findings(run_id=run_id)
        probes_total = store.count_probe_records(run_id)
        if include_records:
            findings = _public_findings(store.list_findings(run_id=run_id, limit=1000))
            probes = public_report(store.list_probe_records(run_id, limit=2000))
        else:
            findings = []
            probes = []
        target = store.get_target(int(run["target_id"])) if run.get("target_id") else None
        report = public_run(run, results)
        return {
            "run": report,
            "target": _mask_target(target) if target else None,
            "results": report["summary"]["checks"],
            "findings": findings,
            "probes": probes,
            "findings_total": findings_total,
            "probes_total": probes_total,
            "progress": engine.get_progress(run_id) or {"percent": run.get("progress") or 0},
        }

    @app.get("/api/runs/{run_id}/chanshui")
    async def get_chanshui_report(run_id: int) -> dict[str, Any]:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        results = store.list_results(run_id)
        probes = store.list_probe_records(run_id, limit=None)
        target = store.get_target(int(run["target_id"])) if run.get("target_id") else None
        return {"report": chanshui_report(run, results, probes, target)}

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
        if not store.get_run(run_id):
            raise HTTPException(404, "run not found")
        return {"ok": engine.cancel(run_id)}

    @app.get("/api/runs/{run_id}/export", response_class=PlainTextResponse)
    async def export_run(run_id: int) -> str:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        results = store.list_results(run_id)
        report = public_run(run, results)
        payload = {
            "exported_at": time.time(),
            "tool": f"aichecker {__version__}",
            "run": report,
            "results": report["summary"]["checks"],
            "findings": _public_findings(store.list_findings(run_id=run_id, limit=None)),
            "probes": public_report(store.list_probe_records(run_id, limit=None)),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)

    @app.get("/api/findings")
    async def list_findings(limit: int = 200,
                            severity: str | None = None,
                            run_id: int | None = None,
                            page: int | None = Query(None, ge=1),
                            page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        # Severity selects the stored historical rows, before current cache
        # annotation. Keep that audit filter and its pagination explicit.
        filter_info = {"severity_filter_basis": "stored_severity"} if severity else {}
        if not pagination_requested(page, page_size):
            return {"findings": _public_findings(store.list_findings(
                run_id=run_id, limit=limit, severity=severity)), **filter_info}
        total = store.count_findings(run_id=run_id, severity=severity)
        paging = resolve_page(page, page_size, total)
        payload = {"findings": _public_findings(store.list_findings(
            run_id=run_id, limit=paging.page_size, offset=paging.offset,
            severity=severity)), **filter_info}
        return with_metadata(payload, paging)

    # --------------------------------------------------------- profiles
    @app.get("/api/profiles")
    async def list_profiles(model: str | None = None,
                            page: int | None = Query(None, ge=1),
                            page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not pagination_requested(page, page_size):
            return {"profiles": store.get_profiles(model=model)}
        paging = resolve_page(page, page_size, store.count_profiles(model=model))
        payload = {"profiles": store.get_profiles(
            model=model, limit=paging.page_size, offset=paging.offset)}
        return with_metadata(payload, paging)

    # ------------------------------------------------------------ banks
    @app.get("/api/banks")
    async def list_banks(page: int | None = Query(None, ge=1),
                          page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        from ..probes.banks import available_banks, bank_summary
        banks = [bank_summary(name) for name in available_banks()]
        payload: dict[str, Any] = {"banks": banks}
        if pagination_requested(page, page_size):
            paging = resolve_page(page, page_size, len(banks))
            payload["banks"] = slice_page(banks, paging)
            return with_metadata(payload, paging)
        return payload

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
    async def list_schedules(page: int | None = Query(None, ge=1),
                             page_size: int | None = Query(None, ge=1, le=100)) -> dict[str, Any]:
        if not pagination_requested(page, page_size):
            return {"schedules": store.list_schedules()}
        paging = resolve_page(page, page_size, store.count_schedules())
        payload = {"schedules": store.list_schedules(
            limit=paging.page_size, offset=paging.offset)}
        return with_metadata(payload, paging)

    @app.post("/api/schedules")
    async def create_schedule(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        target_ids = payload.get("target_ids") or []
        if (not isinstance(target_ids, list) or not target_ids
                or any(isinstance(t, bool) or not isinstance(t, int) for t in target_ids)):
            raise HTTPException(400, "target_ids 必须是非空整数数组")
        if any(not store.get_target(t) for t in target_ids):
            raise HTTPException(404, "部分检测目标不存在")
        interval = payload.get("interval_minutes", 60)
        if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 525600:
            raise HTTPException(400, "interval_minutes 必须是 1 到 525600 的整数")
        suite, _ = _run_options({"suite": payload.get("suite") or None})
        schedule_id = store.add_schedule(
            list(dict.fromkeys(target_ids)), suite or list(DEFAULT_SUITE), interval)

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


_SENSITIVE_INSTANCE_KEYS = {
    "password", "access_token", "username", "admin_key", "api_key", "api_token",
    "authorization", "x-api-key", "cookie", "set-cookie", "secret", "token",
}


def _mask_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("<set>" if str(k).lower() in _SENSITIVE_INSTANCE_KEYS and v
                    else _mask_secrets(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_secrets(v) for v in value]
    return value


def _preserve_masked(incoming: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """A round trip through a masked form must not replace real credentials."""
    out = {}
    for key, value in incoming.items():
        if value == "<set>":
            if key in current:
                out[key] = current[key]
        elif isinstance(value, dict):
            old = current.get(key)
            out[key] = _preserve_masked(value, old if isinstance(old, dict) else {})
        else:
            out[key] = value
    return out


def _validate_target_fields(fields: dict[str, Any], creating: bool = False) -> None:
    for key in ("name", "protocol", "model", "base_url", "api_key",
                "declared_model", "declared_family", "declared_tier"):
        if key in fields and fields[key] is not None and not isinstance(fields[key], str):
            raise HTTPException(400, f"{key} 必须是字符串")
    for key in ("base_url", "model"):
        if creating or key in fields:
            value = fields.get(key)
            if not isinstance(value, str) or not value.strip():
                raise HTTPException(400, f"{key} 不能为空")
            fields[key] = value.strip()
    if "base_url" in fields:
        try:
            url = urlsplit(fields["base_url"])
            valid = (url.scheme in {"http", "https"} and url.hostname
                     and not url.username and not url.password and not url.fragment
                     and not url.query)
            url.port
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(400, "接口地址必须是有效的 HTTP(S) URL，不含账号、密码、查询参数或锚点")
    if "protocol" in fields and fields["protocol"] not in {"openai_chat", "anthropic_messages"}:
        raise HTTPException(400, "不支持的协议，请选择 OpenAI 或 Anthropic 兼容接口")
    for key in ("headers", "extra"):
        if key in fields and not isinstance(fields[key], dict):
            raise HTTPException(400, f"{key} 必须是 JSON 对象")
    if "headers" in fields:
        if any(not isinstance(v, str) for v in fields["headers"].values()):
            raise HTTPException(400, "headers 的值必须是字符串")
    if "enabled" in fields:
        try:
            fields["enabled"] = _coerce_enabled(fields["enabled"])
        except ValueError as exc:
            raise HTTPException(400, str(exc))


def _mask_instance(instance: dict[str, Any]) -> dict[str, Any]:
    return _mask_secrets(instance)


def _mask_target(target: dict[str, Any] | None) -> dict[str, Any] | None:
    if not target:
        return None
    out = dict(target)
    key = str(out.get("api_key") or "")
    out["api_key_masked"] = (key[:4] + "..." + key[-4:]) if len(key) > 8 else ("*" * len(key))
    out.pop("api_key", None)
    out["has_api_key"] = bool(key)
    return _mask_secrets(out)


# ------------------------------------------------------- target filtering
# GET /api/targets 与 POST /api/targets/bulk_toggle 共用同一套筛选语义。
TARGET_FILTER_KEYS = ("instance_id", "account_type", "account", "q", "source", "enabled")

# PATCH /api/targets/{id} 白名单（store.update_target 也认其中大部分字段）。
_TARGET_PATCH_FIELDS = (
    "enabled", "name", "protocol", "model", "base_url", "api_key",
    "declared_model", "declared_family", "declared_tier",
    "headers", "extra", "instance_id", "channel_id",
)
# store.update_target 不覆盖、需要直接写 targets 表的列。
_TARGET_DIRECT_COLUMNS = ("instance_id", "channel_id")

# 旧行 extra 可能缺 account_type / source：统一归到这两个哨兵值，
# 于是 "unknown" / "manual" 也能作为筛选值使用。
UNKNOWN_ACCOUNT_TYPE = "unknown"
MANUAL_SOURCE = "manual"


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _coerce_enabled(value: Any) -> bool:
    """bool / 0 / 1（含 "true"/"false" 等常见写法）-> bool。

    其它值抛 ``ValueError``，由调用方转成 400，而不是把脏值写进库。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"enabled 只接受 true/false/0/1：{value!r}")
    if isinstance(value, float) and value in (0.0, 1.0):
        return bool(int(value))
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"enabled 只接受 true/false/0/1：{value!r}")


def _clean_target_filters(raw: dict[str, Any] | None) -> dict[str, Any]:
    """规范化筛选条件：空值（None/""）丢弃，非法 instance_id/enabled 抛 ValueError。"""
    out: dict[str, Any] = {}
    for key in TARGET_FILTER_KEYS:
        if not isinstance(raw, dict) or key not in raw:
            continue
        value = raw.get(key)
        if value is None or value == "":
            continue
        if key == "enabled":
            out["enabled"] = _coerce_enabled(value)
        elif key == "instance_id":
            try:
                out["instance_id"] = int(str(value).strip())
            except (TypeError, ValueError):
                raise ValueError(f"instance_id 必须是整数：{value!r}")
        else:
            text = str(value).strip()
            if text:
                out[key] = text
    return out


def _target_extra(target: dict[str, Any]) -> dict[str, Any]:
    return _as_dict(target.get("extra"))


def _target_account_type(target: dict[str, Any]) -> str:
    """账号类型（extra.account_type）；缺失 -> "unknown"。匹配时忽略大小写。"""
    value = _target_extra(target).get("account_type")
    text = str(value).strip() if value is not None else ""
    return text or UNKNOWN_ACCOUNT_TYPE


def _target_account(target: dict[str, Any]) -> str:
    """账号名（extra.account_name / extra.account / extra.account_id），缺失 -> ""。"""
    extra = _target_extra(target)
    for key in ("account_name", "account", "account_id"):
        value = extra.get(key)
        text = str(value).strip() if value is not None else ""
        if text:
            return text
    return ""


def _target_source(target: dict[str, Any]) -> str:
    """来源（extra.source，如 panel_sync）；缺失 -> "manual"（手工建的目标）。"""
    value = _target_extra(target).get("source")
    text = str(value).strip() if value is not None else ""
    return text or MANUAL_SOURCE


def _target_enabled(target: dict[str, Any]) -> bool:
    return bool(target.get("enabled"))


def _target_matches(target: dict[str, Any], filters: dict[str, Any]) -> bool:
    if "instance_id" in filters and target.get("instance_id") != filters["instance_id"]:
        return False
    if "enabled" in filters and _target_enabled(target) != filters["enabled"]:
        return False
    if "account_type" in filters and \
            _target_account_type(target).lower() != str(filters["account_type"]).lower():
        return False
    if "source" in filters and \
            _target_source(target).lower() != str(filters["source"]).lower():
        return False
    if "q" in filters:
        needle = str(filters["q"]).lower()
        haystack = " ".join(str(target.get(k) or "")
                            for k in ("name", "base_url", "model")).lower()
        if needle not in haystack:
            return False
    if "account" in filters:
        needle = str(filters["account"]).lower()
        extra = _target_extra(target)
        haystack = " ".join([
            str(extra.get("account_name") or ""),
            str(extra.get("account") or ""),
            str(extra.get("account_id") or ""),
            str(target.get("name") or ""),
            str(target.get("base_url") or ""),
        ]).lower()
        if needle not in haystack:
            return False
    return True


def _select_targets(targets: list[dict[str, Any]],
                    filters: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in targets if _target_matches(t, filters)]


def _target_facets(targets: list[dict[str, Any]],
                   instances: list[dict[str, Any]]) -> dict[str, Any]:
    """筛选下拉框的候选值 —— 只列实际出现过的值。

    统计口径是**全部目标**（不是当前筛选结果），否则选中一个值之后其余选项
    会立刻从下拉框里消失。排序：出现次数降序，其次字典序。
    """

    def tally(values: list[str]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for value in values:
            key = value.lower()
            if key not in counts:
                counts[key] = 0
                seen.setdefault(key, value)      # 保留首次出现的写法用于展示
            counts[key] += 1
        return counts

    def ranked(counts: dict[str, int]) -> list[str]:
        return [seen[key] for key in sorted(counts, key=lambda k: (-counts[k], k))]

    seen: dict[str, str] = {}
    account_types = tally([_target_account_type(t) for t in targets])
    accounts = tally([_target_account(t) for t in targets if _target_account(t)])
    sources = tally([_target_source(t) for t in targets])

    used = {t.get("instance_id") for t in targets if t.get("instance_id") is not None}
    out_instances: list[dict[str, Any]] = []
    for instance in instances:
        if instance.get("id") in used:
            out_instances.append({"id": instance.get("id"),
                                  "kind": instance.get("kind") or "",
                                  "base_url": instance.get("base_url") or ""})
    known = {i["id"] for i in out_instances}
    for instance_id in sorted(i for i in used if i not in known):
        out_instances.append({"id": instance_id, "kind": "", "base_url": ""})
    return {"instances": out_instances, "account_types": ranked(account_types),
            "accounts": ranked(accounts), "sources": ranked(sources)}


def _masked_config(data: dict[str, Any]) -> dict[str, Any]:
    return _mask_secrets(data)


def _run_options(payload: dict[str, Any]) -> tuple[list[str] | None, dict[str, Any]]:
    from ..checks import RETIRED_CHECK_IDS, all_checks
    suite = payload.get("suite")
    if suite is not None:
        if not isinstance(suite, list) or not suite or any(not isinstance(c, str) for c in suite):
            raise HTTPException(400, "suite 必须是非空的检测项数组")
        suite = [check_id for check_id in suite if check_id not in RETIRED_CHECK_IDS]
        if not suite:
            raise HTTPException(400, "所选检测项已移除，请选择可用的检测项")
        known = {check.check_id for check in all_checks()}
        unknown = sorted(set(suite) - known)
        if unknown:
            raise HTTPException(400, f"未知检测项：{', '.join(unknown)}")
        suite = list(dict.fromkeys(suite))
    raw_overrides = payload.get("overrides", {})
    if not isinstance(raw_overrides, dict):
        raise HTTPException(400, "overrides 必须是对象")
    overrides = dict(raw_overrides)
    preset = payload.get("preset")
    if preset is not None:
        selected = next((p for p in get_presets() if p["id"] == preset), None)
        if not selected:
            raise HTTPException(400, "未知检测预设")
        if suite is None:
            suite = list(selected.get("suite") or [])
            if not suite:
                raise HTTPException(400, "进阶检测需要选择检测项")
        overrides = {**selected.get("options", {}), **overrides}
    for key, upper in (("max_requests", 2000), ("max_tokens", 4000000)):
        if key in overrides:
            value = overrides[key]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
                raise HTTPException(400, f"{key} 必须是 1 到 {upper} 的整数")
    return suite, overrides


app = create_app()
