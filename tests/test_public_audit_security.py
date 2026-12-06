import asyncio

import pytest
import httpx

from aichecker.web.app import _normalize_public_base_url, _require_public_destination
from aichecker.models import TargetSpec
from aichecker.probes.client import ProbeClient, PublicPinnedTransport


def test_public_target_normalizer_removes_endpoint_suffix_and_rejects_credentials_query_or_fragment():
    normalized, parsed = _normalize_public_base_url("https://api.example/v1/chat/completions")
    assert normalized == "https://api.example/v1"
    assert parsed.hostname == "api.example"
    for value in (
        "http://user:pass@example.com/v1",
        "https://api.example/v1?token=secret",
        "https://api.example/v1#fragment",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            _normalize_public_base_url(value)


@pytest.mark.asyncio
async def test_public_probe_client_disables_redirect_following():
    spec = TargetSpec(model="gpt-test", base_url="https://api.example/v1",
                      extra={"public_audit": True, "no_redirects": True,
                             "public_dns_ips": ["93.184.216.34"]})
    async with ProbeClient(spec) as client:
        assert client._client.follow_redirects is False


@pytest.mark.asyncio
async def test_public_pinned_transport_connects_to_validated_ip_and_preserves_tls_host():
    observed = {}

    async def handler(request):
        observed["host"] = request.url.host
        observed["host_header"] = request.headers.get("host")
        observed["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, json={"ok": True})

    pinned = PublicPinnedTransport(
        "https://api.example/v1", ["93.184.216.34"], httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=pinned, follow_redirects=False) as client:
        response = await client.get("https://api.example/v1/health")

    assert response.status_code == 200
    assert observed == {
        "host": "93.184.216.34",
        "host_header": "api.example",
        "sni": b"api.example",
    }


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/v1",
    "http://10.0.0.1/v1",
    "http://[::1]/v1",
    "http://localhost/v1",
    "http://service.local/v1",
])
def test_public_audit_blocks_local_and_private_destinations(url):
    _, parsed = _normalize_public_base_url(url)
    with pytest.raises(ValueError):
        asyncio.run(_require_public_destination(parsed))
