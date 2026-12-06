"""Panel discovery regressions, independent of production data and proxies."""
from copy import deepcopy

import httpx
import pytest

from aichecker.config import Config, DEFAULTS
from aichecker.discovery import scanner
from aichecker.discovery.fingerprints import probe_new_api, probe_sub2api
from aichecker.models import PanelKind


def panel_response(kind, request):
    path = request.url.path
    if kind in {"new-api", "one-api"}:
        if path == "/api/status":
            data = {"version": "v0.9.0", "system_name": "New API" if kind == "new-api" else "One API"}
            return httpx.Response(200, json={"success": True, "data": data})
        if path == "/api/setup":
            return httpx.Response(200, json={"success": True, "data": {"status": True}})
        if path == "/":
            return httpx.Response(200, text=f"<title>{kind}</title>")
    if kind == "sub2api":
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/api/v1/auth/me":
            return httpx.Response(401, json={"code": "UNAUTHORIZED", "message": "Authorization header is required"})
        if path == "/setup/status":
            return httpx.Response(200, json={"needs_setup": False})
        if path == "/api/v1/settings/public":
            return httpx.Response(200, json={"site_name": "sub2api", "subscription_enabled": True})
        if path == "/":
            return httpx.Response(200, text="<title>sub2api</title>")
    return httpx.Response(404, json={"error": "not found"})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,expected", [("new-api", PanelKind.NEW_API), ("one-api", PanelKind.ONE_API), ("sub2api", PanelKind.SUB2API)])
async def test_all_three_panel_fingerprints(kind, expected):
    transport = httpx.MockTransport(lambda request: panel_response(kind, request))
    async with httpx.AsyncClient(transport=transport) as client:
        probe = probe_sub2api if kind == "sub2api" else probe_new_api
        actual, confidence, evidence, _ = await probe(client, "http://127.0.0.1:3000")
    assert actual == expected
    assert confidence >= 0.3
    assert any(item.matched for item in evidence)


@pytest.mark.asyncio
async def test_html_fallback_is_not_a_new_api_panel():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="<html><title>Website</title></html>"))) as client:
        _, confidence, _, _ = await probe_new_api(client, "http://127.0.0.1:3000")
    assert confidence < 0.3


@pytest.mark.asyncio
async def test_local_discovery_ignores_outbound_proxy(monkeypatch):
    original = httpx.AsyncClient
    options = []

    def client(**kwargs):
        options.append(kwargs)
        return original(transport=httpx.MockTransport(
            lambda request: panel_response("one-api", request)), **kwargs)

    monkeypatch.setattr(scanner.httpx, "AsyncClient", client)
    info = await scanner.fingerprint_base_url("http://127.0.0.1:3001")
    assert options[0]["trust_env"] is False
    assert info.kind == PanelKind.ONE_API


@pytest.mark.asyncio
async def test_http_discovery_returns_all_three_kinds(monkeypatch):
    cfg = Config(deepcopy(DEFAULTS))
    cfg.data["discovery"]["candidate_ports"] = [3000, 3001, 8080]
    original = httpx.AsyncClient
    mapping = {3000: "new-api", 3001: "one-api", 8080: "sub2api"}

    def client(**kwargs):
        return original(transport=httpx.MockTransport(
            lambda request: panel_response(mapping[request.url.port], request)), **kwargs)

    async def open_ports(*_):
        return [3000, 3001, 8080]

    monkeypatch.setattr(scanner.httpx, "AsyncClient", client)
    monkeypatch.setattr(scanner, "scan_ports", open_ports)
    found = await scanner.discover_http(cfg)
    assert {item.kind for item in found} == {PanelKind.NEW_API, PanelKind.ONE_API, PanelKind.SUB2API}
