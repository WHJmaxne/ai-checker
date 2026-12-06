"""HTTP fingerprints for known panels.

Every probe is a cheap GET that a healthy panel answers without auth.
Confidence is a weighted sum of matched signals, so a partial match still
produces a ranked hypothesis instead of nothing.
"""
from __future__ import annotations

from typing import Any

import httpx

from ..models import FingerprintEvidence, PanelKind


# --------------------------------------------------------------------------
async def probe_new_api(client: httpx.AsyncClient, base: str) -> tuple[PanelKind, float, list[FingerprintEvidence], dict[str, Any]]:
    evidence: list[FingerprintEvidence] = []
    meta: dict[str, Any] = {}
    score = 0.0

    r = await _get(client, base + "/api/status")
    if r is not None:
        data = _json(r)
        version = ""
        system_name = ""
        payload: Any = data
        if isinstance(data, dict):
            payload = data.get("data") if isinstance(data.get("data"), dict) else data
            if isinstance(payload, dict):
                version = str(payload.get("version") or "")
                system_name = str(payload.get("system_name") or "")
        matched = r.status_code == 200 and isinstance(payload, dict) and bool(version or system_name)
        evidence.append(FingerprintEvidence(
            probe="GET /api/status", status=r.status_code, matched=matched,
            detail=f"version={version!r} system_name={system_name!r}"))
        if matched:
            score += 0.30
        if version:
            score += 0.15
            meta["version"] = version
        if system_name:
            meta["title"] = system_name
            low = system_name.lower()
            if "new api" in low or "new-api" in low:
                score += 0.25
                meta["variant"] = "new-api"
            elif "veloera" in low:
                score += 0.25
                meta["variant"] = "veloera"
            elif "one api" in low or "one-api" in low:
                score += 0.20
                meta["variant"] = "one-api"
            elif "sub2api" in low:
                score += 0.25
                meta["variant"] = "sub2api"
        # variant-only fields (account-hub research fingerprints)
        if isinstance(payload, dict):
            if any(str(k).startswith("rix_") for k in payload):
                meta["variant"] = "rix-api"
                score += 0.2
                evidence.append(FingerprintEvidence(
                    probe="GET /api/status (rix_* fields)", matched=True,
                    detail="Rix-API variant"))
            if "ShellApiLogOptimizerEnabled" in payload:
                meta["variant"] = "shell-api"
                score += 0.2
                evidence.append(FingerprintEvidence(
                    probe="GET /api/status (ShellApiLogOptimizerEnabled)",
                    matched=True, detail="Shell-API variant"))
            if "system_name" not in payload and version:
                # one-api answers /api/status without system_name
                score += 0.1
                meta.setdefault("variant", "one-api")

    r = await _get(client, base + "/api/setup")
    if r is not None and r.status_code == 200:
        data = _json(r)
        ok = isinstance(data, dict) and ("data" in data and isinstance(data["data"], dict))
        if ok:
            score += 0.15
            evidence.append(FingerprintEvidence(
                probe="GET /api/setup", status=r.status_code, matched=True,
                detail=str(data.get("data"))[:200]))
        else:
            evidence.append(FingerprintEvidence(
                probe="GET /api/setup", status=r.status_code, matched=False,
                detail="unexpected body"))

    r = await _get(client, base + "/api/status", headers={"Accept": "application/json"})
    if r is not None and r.headers.get("x-oneapi-version"):
        score += 0.2
        meta["header_version"] = r.headers["x-oneapi-version"]
        evidence.append(FingerprintEvidence(
            probe="header X-Oneapi-Version", status=r.status_code, matched=True,
            detail=r.headers["x-oneapi-version"]))

    r = await _get(client, base + "/")
    if r is not None and r.status_code < 400:
        text = (r.text or "")[:20000].lower()
        for marker in ("new api", "new-api", "one api", "one-api", "sub2api"):
            if marker in text:
                score += 0.10
                evidence.append(FingerprintEvidence(
                    probe="GET / (html)", status=r.status_code, matched=True,
                    detail=f"page contains {marker!r}"))
                break
        # panel variants (fingerprints from account-hub research)
        title_match = None
        import re as _re
        m = _re.search(r"<title[^>]*>([^<]{1,120})</title>", r.text or "", _re.I)
        if m:
            title_match = m.group(1).strip()
            meta["html_title"] = title_match
            low_title = title_match.lower()
            for variant_marker, variant_name in (
                    ("veloera", "veloera"), ("one hub", "one-hub"),
                    ("one-hub", "one-hub"), ("done hub", "done-hub"),
                    ("done-hub", "done-hub"), ("sub2api", "sub2api")):
                if variant_marker in low_title:
                    score += 0.15
                    meta["variant"] = variant_name
                    break

    kind = PanelKind.NEW_API
    variant = meta.get("variant")
    if variant == "one-api":
        kind = PanelKind.ONE_API
    elif variant == "sub2api":
        kind = PanelKind.SUB2API
    return kind, min(1.0, score), evidence, meta


async def probe_sub2api(client: httpx.AsyncClient, base: str) -> tuple[PanelKind, float, list[FingerprintEvidence], dict[str, Any]]:
    """Sub2API-specific probes.

    Source-verified endpoints (docs/analysis/03-sub2api.md):
    ``GET /health``, ``GET /setup/status`` (returns ``needs_setup``) and
    ``GET /api/v1/settings/public``.  The app listens on 8080 by default
    (PG/Redis are not published).
    """
    evidence: list[FingerprintEvidence] = []
    meta: dict[str, Any] = {}
    score = 0.0

    r = await _get(client, base + "/health")
    if r is not None:
        data = _json(r)
        matched = r.status_code == 200
        evidence.append(FingerprintEvidence(
            probe="GET /health", status=r.status_code, matched=matched,
            detail=str(data)[:160] if data is not None else (r.text or "")[:120]))
        if matched:
            score += 0.20

    # Precise sub2api fingerprint (from account-hub research): an unauthenticated
    # /api/v1/auth/me answers 401 with this exact envelope.
    r = await _get(client, base + "/api/v1/auth/me")
    if r is not None and r.status_code in (401, 403):
        body = r.text or ""
        if "UNAUTHORIZED" in body and "Authorization header is required" in body:
            score += 0.45
            evidence.append(FingerprintEvidence(
                probe="GET /api/v1/auth/me", status=r.status_code, matched=True,
                detail="exact sub2api 401 envelope"))
        else:
            evidence.append(FingerprintEvidence(
                probe="GET /api/v1/auth/me", status=r.status_code, matched=False,
                detail=body[:120]))

    r = await _get(client, base + "/setup/status")
    if r is not None:
        data = _json(r)
        blob = str(data)
        matched = r.status_code == 200 and isinstance(data, dict) and (
            "needs_setup" in blob or "setup" in blob.lower())
        evidence.append(FingerprintEvidence(
            probe="GET /setup/status", status=r.status_code, matched=matched,
            detail=str(data)[:180]))
        if matched:
            score += 0.35
            if isinstance(data, dict):
                nested = data.get("data") if isinstance(data.get("data"), dict) else data
                meta["needs_setup"] = nested.get("needs_setup")

    r = await _get(client, base + "/api/v1/settings/public")
    if r is not None:
        data = _json(r)
        matched = r.status_code == 200 and data is not None
        blob = str(data)[:400]
        evidence.append(FingerprintEvidence(
            probe="GET /api/v1/settings/public", status=r.status_code,
            matched=matched, detail=blob[:180]))
        if matched:
            score += 0.25
            low = blob.lower()
            if any(tok in low for tok in ("sub2api", "subscription", "订阅",
                                          "claude", "gemini", "grok")):
                score += 0.15

    for path in ("/api/status", "/api/config/public", "/api/site/info"):
        r = await _get(client, base + path)
        if r is None or r.status_code >= 400:
            continue
        blob = str(_json(r) or r.text)[:300]
        low = blob.lower()
        if any(tok in low for tok in ("sub2api", "订阅", "subscription", "拼车")):
            score += 0.2
            evidence.append(FingerprintEvidence(
                probe=f"GET {path}", status=r.status_code, matched=True,
                detail=blob[:150]))
            break

    r = await _get(client, base + "/")
    if r is not None and r.status_code < 400:
        text = (r.text or "")[:40000].lower()
        hits = [m for m in ("sub2api", "订阅", "subscription", "拼车", "claude",
                            "gemini", "grok") if m in text]
        if hits:
            score += 0.15 + 0.05 * min(3, len(hits))
            evidence.append(FingerprintEvidence(
                probe="GET / (html)", status=r.status_code, matched=True,
                detail=f"markers: {hits[:5]}"))

    for path in ("/v1/models",):
        r = await _get(client, base + path)
        if r is not None and r.status_code in (200, 401, 403):
            evidence.append(FingerprintEvidence(
                probe=f"GET {path}", status=r.status_code,
                matched=r.status_code == 200, detail=(r.text or "")[:120]))
            score += 0.1 if r.status_code == 200 else 0.05

    return PanelKind.SUB2API, min(1.0, score), evidence, meta


async def probe_generic(client: httpx.AsyncClient, base: str) -> tuple[PanelKind, float, list[FingerprintEvidence], dict[str, Any]]:
    """OpenAI/Anthropic-compatible data plane without a known panel."""
    evidence: list[FingerprintEvidence] = []
    meta: dict[str, Any] = {}
    score = 0.0

    r = await _get(client, base + "/v1/models")
    if r is not None:
        data = _json(r)
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            score += 0.5
            meta["model_count"] = len(data["data"])
            evidence.append(FingerprintEvidence(
                probe="GET /v1/models", status=r.status_code, matched=True,
                detail=f"{len(data['data'])} models"))
        elif r.status_code in (401, 403):
            score += 0.25
            evidence.append(FingerprintEvidence(
                probe="GET /v1/models", status=r.status_code, matched=True,
                detail="auth required (endpoint exists)"))

    r = await _get(client, base + "/v1/models/anthropic", headers={"anthropic-version": "2023-06-01"})
    if r is not None and r.status_code in (200, 401, 403):
        score += 0.2
        evidence.append(FingerprintEvidence(
            probe="GET /v1/models (anthropic)", status=r.status_code, matched=True,
            detail="anthropic-compatible surface present"))

    kind = PanelKind.GENERIC_OPENAI
    return kind, min(1.0, score), evidence, meta


PROBES = [
    ("new-api", probe_new_api),
    ("sub2api", probe_sub2api),
    ("generic", probe_generic),
]


# --------------------------------------------------------------------------
async def _get(client: httpx.AsyncClient, url: str,
               headers: dict[str, str] | None = None) -> httpx.Response | None:
    try:
        return await client.get(url, headers=headers)
    except Exception:
        return None


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:
        return None
