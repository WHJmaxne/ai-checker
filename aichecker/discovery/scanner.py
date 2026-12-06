"""Port scanning + HTTP fingerprinting of local panels."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from ..config import Config
from ..models import FingerprintEvidence, InstanceInfo, PanelKind
from ..store import Store
from . import fingerprints

ProgressCb = Callable[[str, float], None] | None


async def scan_ports(host: str, ports: list[int], timeout_s: float,
                     concurrency: int) -> list[int]:
    sem = asyncio.Semaphore(max(1, concurrency))
    open_ports: list[int] = []

    async def probe(port: int) -> None:
        async with sem:
            try:
                future = asyncio.open_connection(host, port)
                reader, writer = await asyncio.wait_for(future, timeout=timeout_s)
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                open_ports.append(port)
            except Exception:
                return

    await asyncio.gather(*(probe(p) for p in ports))
    return sorted(open_ports)


def _base_urls_for_port(host: str, port: int) -> list[str]:
    scheme_host = host
    if ":" in host and not host.startswith("["):
        scheme_host = f"[{host}]"
    if port in (443, 8443):
        return [f"https://{scheme_host}:{port}", f"http://{scheme_host}:{port}"]
    return [f"http://{scheme_host}:{port}"]


async def fingerprint_base_url(base_url: str, timeout_ms: int = 4000,
                               store: Store | None = None) -> InstanceInfo:
    """Run all panel probes against one base URL; keep the best hypothesis."""
    timeout = httpx.Timeout(timeout_ms / 1000.0, connect=timeout_ms / 1000.0)
    best: InstanceInfo | None = None
    hostname = urlsplit(base_url).hostname or ""
    local = hostname in {"localhost", "host.docker.internal", "gateway.docker.internal"}
    try:
        address = ipaddress.ip_address(hostname)
        local = local or address.is_loopback or address.is_private
    except ValueError:
        pass
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                 verify=False, trust_env=not local) as client:
        for name, probe in fingerprints.PROBES:
            try:
                kind, score, evidence, meta = await probe(client, base_url)
            except Exception as exc:
                kind, score, evidence, meta = PanelKind.UNKNOWN, 0.0, [
                    FingerprintEvidence(probe=name, matched=False,
                                        detail=f"{type(exc).__name__}: {exc}")], {}
            if score <= 0.05:
                continue
            info = InstanceInfo(
                kind=kind, base_url=base_url, source="port-scan",
                confidence=round(score, 3), evidence=evidence, meta=meta,
                title=str(meta.get("title") or ""), version=str(meta.get("version") or ""),
            )
            if best is None or info.confidence > best.confidence:
                best = info
    if best is None:
        best = InstanceInfo(kind=PanelKind.UNKNOWN, base_url=base_url,
                            source="port-scan", confidence=0.0)
    return best


async def discover_http(cfg: Config, store: Store | None = None,
                        progress: ProgressCb = None,
                        extra_ports: list[int] | None = None) -> list[InstanceInfo]:
    """Port scan + fingerprint on configured hosts."""
    cfg_disc = cfg.section("discovery")
    hosts = cfg_disc.get("scan_hosts") or ["127.0.0.1"]
    if cfg_disc.get("scan_localhost", True):
        for local in ("127.0.0.1",):
            if local not in hosts:
                hosts.append(local)
    ports = list(cfg_disc.get("candidate_ports") or [])
    if cfg_disc.get("full_port_scan"):
        ports = list(range(1, 65536))
    if extra_ports:
        ports = sorted(set(ports) | set(extra_ports))
    timeout_s = float(cfg_disc.get("port_scan_timeout_ms") or 350) / 1000.0
    concurrency = int(cfg_disc.get("port_scan_concurrency") or 128)

    found: list[InstanceInfo] = []
    total_hosts = len(hosts)
    for idx, host in enumerate(hosts):
        if progress:
            progress(f"扫描 {host} 端口…", idx / max(1, total_hosts))
        open_ports = await scan_ports(host, ports, timeout_s, concurrency)
        if progress:
            progress(f"{host}: 发现 {len(open_ports)} 个开放端口，正在指纹识别…",
                     (idx + 0.5) / max(1, total_hosts))
        results = []
        for port in open_ports:
            for base_url in _base_urls_for_port(host, port):
                info = await fingerprint_base_url(
                    base_url, int(cfg_disc.get("http_timeout_ms") or 4000))
                if info.confidence >= 0.3:
                    results.append(info)
                    break
        # keep the highest-confidence result per port
        best_per_port: dict[int, InstanceInfo] = {}
        for info in results:
            port = _port_of(info.base_url)
            if port not in best_per_port or info.confidence > best_per_port[port].confidence:
                best_per_port[port] = info
        found.extend(best_per_port.values())
    if progress:
        progress(f"HTTP 指纹完成，命中 {len(found)} 个面板", 1.0)
    if store is not None:
        for info in found:
            try:
                store.upsert_instance(
                    kind=info.kind.value, base_url=info.base_url, title=info.title,
                    version=info.version, source=info.source,
                    confidence=info.confidence,
                    evidence=[e.model_dump() for e in info.evidence], meta=info.meta)
            except Exception:
                pass
    return found


def _port_of(url: str) -> int:
    try:
        parsed = httpx.URL(url)
        if parsed.port:
            return parsed.port
        return 443 if parsed.scheme == "https" else 80
    except Exception:
        return 0


async def discover_all(cfg: Config, store: Store | None = None,
                       progress: ProgressCb = None) -> dict[str, Any]:
    """All discovery lanes; returns instances and findings."""
    report: dict[str, Any] = {"instances": [], "files": [], "docker": [],
                              "databases": [], "errors": []}
    if not cfg.get("discovery", "enabled", default=True):
        return report

    try:
        http_hits = await discover_http(cfg, store, progress)
        report["instances"].extend([i.model_dump(mode="json") for i in http_hits])
    except Exception as exc:
        report["errors"].append(f"http discovery: {type(exc).__name__}: {exc}")

    if cfg.get("discovery", "scan_local_files", default=True):
        from . import local_files
        try:
            file_report = local_files.scan(cfg, store, progress)
            report["files"] = file_report.get("files", [])
            report["databases"] = file_report.get("databases", [])
            report["configs"] = file_report.get("configs", [])
            report["instances"].extend(file_report.get("instances", []))
        except Exception as exc:
            report["errors"].append(f"file scan: {type(exc).__name__}: {exc}")

    if cfg.get("discovery", "docker_inspect", default=True):
        from . import local_files as lf
        try:
            docker_report = await lf.docker_scan(cfg, store)
            report["docker"] = docker_report.get("containers", [])
            report["instances"].extend(docker_report.get("instances", []))
        except Exception as exc:
            report["errors"].append(f"docker scan: {type(exc).__name__}: {exc}")

    # Cross-lane linking happens AFTER every lane has run: the docker lane is
    # what reveals a container's bind mounts, which is the strongest possible
    # link between a panel instance and the config file / database it owns.
    # Link panel databases found on disk to same-kind instances: this is what
    # enables the credential-free billing audit paths (options/pricing, logs).
    try:
        from . import local_files as _lf
        report["database_links"] = _lf.link_databases_to_instances(
            store, report.get("databases", [])) if store is not None else []
    except Exception as exc:
        report["errors"].append(f"db link: {type(exc).__name__}: {exc}")

    # Attach config.yaml candidates (DSN / pricing source) to their instance.
    try:
        from . import local_files as _lf
        report["config_links"] = _lf.link_configs_to_instances(
            store, report.get("configs", [])) if store is not None else []
    except Exception as exc:
        report["errors"].append(f"config link: {type(exc).__name__}: {exc}")

    # Several lanes legitimately describe the same panel; the store merges them
    # into one row, and the report should not list it twice.
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for inst in report["instances"]:
        key = (str(inst.get("kind") or ""), str(inst.get("base_url") or ""))
        current = deduped.get(key)
        if current is None or float(inst.get("confidence") or 0) >                 float(current.get("confidence") or 0):
            deduped[key] = inst
    report["instances"] = list(deduped.values())
    return report


def local_ip_addresses() -> list[str]:
    out: set[str] = set()
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            addr = info[4][0]
            try:
                ip = ipaddress.ip_address(addr)
                if ip.version == 4 and not ip.is_loopback:
                    out.add(addr)
            except Exception:
                continue
    except Exception:
        pass
    return sorted(out)
