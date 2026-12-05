"""Local file / Docker inspection: find panel databases, env config and
container mappings so a same-machine deployment can be read directly.

Read-only everywhere: SQLite files are opened with ``mode=ro`` URI, no file
in a scanned directory is executed, and nothing is written outside our own
data directory.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Any, Callable

from ..config import PROJECT_ROOT, Config
from ..models import InstanceInfo, PanelKind
from ..store import Store

ProgressCb = Callable[[str, float], None] | None

PANEL_DB_NAMES = {
    "one-api.db": PanelKind.ONE_API,
    "new-api.db": PanelKind.NEW_API,
    "newapi.db": PanelKind.NEW_API,
    "sub2api.db": PanelKind.SUB2API,
    "sub2api.sqlite": PanelKind.SUB2API,
    "data.db": PanelKind.UNKNOWN,
    "panel.db": PanelKind.UNKNOWN,
}

DEFAULT_ROOTS_WINDOWS = [
    r"C:\ProgramData", r"C:\Program Files", r"C:\Program Files (x86)",
    r"C:\opt", r"C:\srv", r"D:\opt", r"D:\srv", r"D:\docker", r"D:\apps",
]
DEFAULT_ROOTS_POSIX = ["/opt", "/srv", "/var/lib", "/var/lib/docker/volumes",
                       "/root", "/home", "/usr/local", "/data"]

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "site-packages",
             "Cache", "cache", "logs", "log", ".cache", "dist", "build", "target",
             "AppData", "$Recycle.Bin", "Windows", "System32", "SysWOW64",
             # our own analysis clones / data must never become "discovered panels"
             ".research", ".tmp", "tmp"}

ENV_KEYS_OF_INTEREST = (
    "SQL_DSN", "SESSION_SECRET", "REDIS_CONN_STRING", "PORT", "TZ",
    "SUB2API_", "DATABASE_URL", "DB_", "MYSQL_", "POSTGRES_", "ADMIN_",
)


# --------------------------------------------------------------------------
def _roots(cfg: Config) -> list[pathlib.Path]:
    # Ordered by likelihood: explicit roots, then the tool's own tree and the
    # user's project dirs, then data drives, and system directories LAST — a
    # greedy system directory must never starve the roots where deployments
    # actually live (measured: Program Files consumed the whole budget before
    # D:\ was ever visited).
    roots: list[pathlib.Path] = []
    for extra in cfg.get("discovery", "extra_scan_roots", default=[]) or []:
        try:
            roots.append(pathlib.Path(extra))
        except Exception:
            continue
    roots.append(PROJECT_ROOT)
    try:
        home = pathlib.Path.home()
        roots.append(home)
        for name in ("Desktop", "Documents", "Downloads", "projects", "code",
                     "src", "work", "AI工作"):
            candidate = home / name
            if candidate.exists():
                roots.append(candidate)
    except Exception:
        pass
    if os.name == "nt":
        for drive in ("D:", "E:", "F:", "G:"):
            p = pathlib.Path(drive + "\\")
            if p.exists():
                roots.append(p)
        for name in ("opt", "srv", "docker", "apps", "dev", "code", "projects"):
            for drive in ("C:", "D:", "E:"):
                candidate = pathlib.Path(drive + "\\") / name
                if candidate.exists():
                    roots.append(candidate)
        roots += [pathlib.Path(p) for p in DEFAULT_ROOTS_WINDOWS]
    else:
        roots += [pathlib.Path(p) for p in DEFAULT_ROOTS_POSIX]
    out: list[pathlib.Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            if root.exists() and str(root) not in seen:
                seen.add(str(root))
                out.append(root)
        except Exception:
            continue
    return out


def _looks_like_panel_config(text: str) -> bool:
    """Cheap content sniff: relay panel configs have a database block plus a
    server/redis/jwt block, and are small.  Keeps us from YAML-parsing every
    unrelated config on the machine."""
    if not text or len(text) > 600_000:
        return False
    lowered = text.lower()
    if "database:" not in lowered or "host:" not in lowered:
        return False
    return "server:" in lowered or "redis:" in lowered or "jwt:" in lowered


def _scan_targeted_configs(root: pathlib.Path, files: list[dict[str, Any]],
                           configs: list[dict[str, Any]]) -> None:
    """Check the documented deployment locations for a panel config before the
    generic walk (depth <= 3 globs, cheap)."""
    candidates: list[pathlib.Path] = [root / "config.yaml",
                                      root / "config" / "config.yaml"]
    try:
        for child in root.iterdir():
            if not child.is_dir() or child.name in SKIP_DIRS:
                continue
            candidates.append(child / "config.yaml")
            candidates.append(child / "data" / "config.yaml")
            candidates.append(child / "deploy" / "config.yaml")
            candidates.append(child / "deploy" / "data" / "config.yaml")
            try:
                for grandchild in child.iterdir():
                    if not grandchild.is_dir() or grandchild.name in SKIP_DIRS:
                        continue
                    candidates.append(grandchild / "config.yaml")
                    candidates.append(grandchild / "data" / "config.yaml")
                    candidates.append(grandchild / "deploy" / "config.yaml")
                    candidates.append(grandchild / "deploy" / "data" / "config.yaml")
            except Exception:
                continue
    except Exception:
        pass
    known = {str(f.get("path")) for f in files}
    for path in candidates:
        try:
            if not path.is_file() or str(path) in known:
                continue
            if not _looks_like_panel_config(_safe_read(str(path))):
                continue
            parsed = parse_sub2api_config(str(path))
            if not parsed.get("pg_dsn"):
                continue
            files.append({"path": str(path), "kind": "sub2api-config",
                          "server_port": parsed.get("server_port"),
                          "database": parsed.get("database"),
                          "pg_dsn": parsed.get("pg_dsn")})
            configs.append({"path": str(path), "server_port": parsed.get("server_port"),
                            "database": parsed.get("database"),
                            "pg_dsn": parsed.get("pg_dsn")})
        except Exception:
            continue


def _port_listening(host: str, port: int, timeout_s: float = 0.6) -> bool:
    """Cheap TCP check used to validate compose/docker-derived hypotheses.

    A compose file on disk is only *evidence of intent*: if nothing listens on
    the mapped port it must not become a discovered instance.
    """
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except Exception:
        return False


# Images that are infrastructure, never a relay panel.  Necessary because
# panels are usually composed together with their database/cache, and the
# container *names* (e.g. "sub2api-postgres") would otherwise match.
INFRA_IMAGE_TOKENS = (
    "postgres", "mysql", "mariadb", "redis", "valkey", "mongo",
    "rabbitmq", "kafka", "zookeeper", "etcd", "minio", "clickhouse",
    "nginx", "caddy", "traefik", "cloudflared", "portainer", "watchtower",
)


def _panel_kind_from(image: str, name: str) -> str | None:
    """Panel kind from the *image* first; the container name is only a fallback
    and never overrides an infrastructure image."""
    low_image = (image or "").lower()
    if any(token in low_image for token in INFRA_IMAGE_TOKENS):
        return None
    for token, kind in (("sub2api", PanelKind.SUB2API.value),
                        ("new-api", PanelKind.NEW_API.value),
                        ("newapi", PanelKind.NEW_API.value),
                        ("one-api", PanelKind.ONE_API.value),
                        ("oneapi", PanelKind.ONE_API.value),
                        ("one-hub", PanelKind.ONE_HUB.value),
                        ("veloera", PanelKind.VELOERA.value)):
        if token in low_image:
            return kind
    low_name = (name or "").lower()
    for token, kind in (("sub2api", PanelKind.SUB2API.value),
                        ("new-api", PanelKind.NEW_API.value),
                        ("one-api", PanelKind.ONE_API.value)):
        # name fallback only when the name does not look like a side-car of a
        # bigger stack (…-postgres / …-redis / …-db)
        if token in low_name and not re.search(r"-(postgres|redis|db|mysql|mongo)\b",
                                               low_name):
            return kind
    return None


def _http_panel_check(base_url: str, kind: str, timeout_s: float = 2.5) -> bool:
    """Synchronous HTTP shape check used by the file/compose/docker lanes.

    A listening port is not enough: it must answer like the panel it claims to
    be (sub2api: /health or /setup/status; new-api/one-api: /api/status).
    """
    import urllib.request
    if not base_url:
        return False
    paths = ("/health", "/setup/status") if "sub2api" in (kind or "").lower() \
        else ("/api/status", "/health")
    for path in paths:
        try:
            with urllib.request.urlopen(base_url.rstrip("/") + path,
                                        timeout=timeout_s) as resp:
                body = resp.read(4096).decode("utf-8", "replace")
        except Exception:
            continue
        low = body.lower()
        if '"status":"ok"' in low or '"status": "ok"' in low or "needs_setup" in low:
            return True
        if '"success":true' in low or '"success": true' in low:
            return True
    return False


def _walk(root: pathlib.Path, deadline: float, max_depth: int = 5):
    """Bounded walk; yields (path, is_dir) without following symlinks."""
    stack: list[tuple[pathlib.Path, int]] = [(root, 0)]
    while stack:
        if time.time() > deadline:
            return
        current, depth = stack.pop()
        try:
            entries = list(os.scandir(current))
        except Exception:
            continue
        for entry in entries:
            if time.time() > deadline:
                return
            try:
                if entry.name in SKIP_DIRS:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth < max_depth:
                        stack.append((pathlib.Path(entry.path), depth + 1))
                    yield entry.path, True
                elif entry.is_file(follow_symlinks=False):
                    yield entry.path, False
            except Exception:
                continue


def scan(cfg: Config, store: Store | None = None,
         progress: ProgressCb = None) -> dict[str, Any]:
    """Scan local filesystem for panel databases / env / compose files."""
    deadline = time.time() + float(cfg.get("discovery", "max_file_scan_seconds") or 25)
    own_paths = {str(cfg.db_path.resolve()).lower(), str(PROJECT_ROOT.resolve()).lower()}
    files: list[dict[str, Any]] = []
    databases: list[dict[str, Any]] = []
    configs: list[dict[str, Any]] = []
    instances: list[dict[str, Any]] = []
    roots = _roots(cfg)
    read_dbs = bool(cfg.get("discovery", "read_panel_databases", default=True))

    for idx, root in enumerate(roots):
        now = time.time()
        if now > deadline:
            break
        if progress:
            progress(f"扫描本地文件：{root}", idx / max(1, len(roots)))
        # Fair share: an enormous root (Program Files, a full profile) must not
        # consume the budget before the roots where deployments live.
        left = max(1, len(roots) - idx)
        slice_deadline = min(deadline, now + max(3.0, (deadline - now) / left))
        _scan_targeted_configs(root, files, configs)
        for path_str, is_dir in _walk(root, slice_deadline):
            if is_dir:
                continue
            low_path = str(pathlib.Path(path_str).resolve()).lower()
            if any(low_path == own or low_path.startswith(own + os.sep)
                   for own in own_paths if own):
                continue  # our own DB / project tree must not look like a panel
            name = os.path.basename(path_str).lower()
            kind: PanelKind | None = PANEL_DB_NAMES.get(name)
            if kind is None and name.endswith(".db") and _looks_like_panel_db(path_str):
                kind = PanelKind.UNKNOWN
            if kind is not None:
                entry = {"path": path_str, "kind": kind.value, "size": _size(path_str)}
                files.append(entry)
                if read_dbs:
                    info = _read_panel_db(path_str, kind)
                    if info:
                        databases.append(info)
                continue
            elif name in ("config.yaml", "config.yml") and (
                    "sub2api" in path_str.lower()
                    or _looks_like_panel_config(_safe_read(path_str))):
                parsed = parse_sub2api_config(path_str)
                if parsed.get("pg_dsn"):
                    entry = {"path": path_str, "kind": "sub2api-config",
                             "server_port": parsed.get("server_port"),
                             "database": parsed.get("database"),
                             "pg_dsn": parsed.get("pg_dsn")}
                    if not _path_seen(files, configs, path_str):
                        files.append(entry)
                        configs.append({k: entry[k] for k in
                                        ("path", "server_port", "database", "pg_dsn")})
                continue
            if name == ".env" or name.startswith(".env"):
                parsed = _parse_env(path_str)
                interesting = {k: v for k, v in parsed.items()
                               if any(k.startswith(p) for p in ENV_KEYS_OF_INTEREST)}
                if interesting:
                    files.append({"path": path_str, "kind": "env",
                                  "keys": sorted(interesting.keys())})
            elif name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml",
                          "compose.yaml"):
                compose = _parse_compose(path_str)
                if compose:
                    files.append({"path": path_str, "kind": "compose",
                                  "services": compose.get("services", []),
                                  "instances_hint": compose.get("instances", [])})
                    for inst in compose.get("instances", []):
                        # validate: the mapped port must be open AND speak the
                        # panel's HTTP shape — a compose file alone (or a DB
                        # service in the same project) is not an instance
                        port = _port_of_url(inst.get("base_url", ""))
                        if port and _port_listening("127.0.0.1", port) and \
                                _http_panel_check(inst.get("base_url", ""), inst.get("kind", "")):
                            instances.append(inst)
                        else:
                            files[-1].setdefault("unreachable_services", []).append(
                                {"kind": inst.get("kind"), "port": port})

    if store is not None:
        for inst in instances:
            if not inst.get("base_url"):
                continue
            try:
                store.upsert_instance(
                    kind=inst.get("kind", "unknown"), base_url=inst["base_url"],
                    title=inst.get("title", ""), version="", source=inst.get("source", "file"),
                    confidence=inst.get("confidence", 0.5),
                    evidence=inst.get("evidence", []), meta=inst.get("meta", {}))
            except Exception:
                pass

    return {"files": files, "databases": databases, "configs": configs,
            "instances": instances}


# --------------------------------------------------------------------------
def _path_seen(files: list[dict[str, Any]], configs: list[dict[str, Any]],
               path: str) -> bool:
    """Windows paths are case-insensitive: the same file must not be recorded
    twice through differently-cased roots."""
    key = os.path.normcase(os.path.abspath(path))
    for entry in files:
        if os.path.normcase(os.path.abspath(str(entry.get("path") or ""))) == key:
            return True
    for entry in configs:
        if os.path.normcase(os.path.abspath(str(entry.get("path") or ""))) == key:
            return True
    return False


def _safe_read(path: str, limit: int = 200_000) -> str:
    try:
        if os.path.getsize(path) > limit * 4:
            return ""
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace")[:limit]
    except Exception:
        return ""


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except Exception:
        return 0


# Table combinations that only real relay panels have (avoids matching
# unrelated apps that merely happen to own a "channels" table).
_PANEL_TABLE_SIGNATURES = [
    {"channels", "tokens"},          # one-api
    {"channels", "abilities"},       # new-api
    {"accounts", "subscriptions"},   # sub2api
    {"channels", "users", "logs"},   # other relay forks
]


def _looks_like_panel_db(path: str) -> bool:
    try:
        if os.path.getsize(path) > 400 * 1024 * 1024:
            return False
        con = sqlite3.connect(f"file:{pathlib.Path(path).as_posix()}?mode=ro", uri=True, timeout=3)
        try:
            rows = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            names = {r[0].lower() for r in rows}
            return any(sig <= names for sig in _PANEL_TABLE_SIGNATURES)
        finally:
            con.close()
    except Exception:
        return False


def _read_panel_db(path: str, kind: PanelKind) -> dict[str, Any] | None:
    """Read channel/account rows from a panel SQLite database (read-only)."""
    try:
        con = sqlite3.connect(f"file:{pathlib.Path(path).as_posix()}?mode=ro",
                              uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            lower = {t.lower(): t for t in tables}
            panel_kind = _detect_panel_kind(lower)
            out: dict[str, Any] = {"path": path, "tables": tables,
                                   "panel_kind": panel_kind}
            channels: list[dict[str, Any]] = []
            for table_name in ("channels", "accounts", "subscriptions", "upstreams"):
                actual = lower.get(table_name)
                if not actual:
                    continue
                cols = [r[1] for r in con.execute(f'PRAGMA table_info("{actual}")')]
                colset = {c.lower() for c in cols}
                select_cols = [c for c in cols if c.lower() in {
                    "id", "name", "type", "status", "key", "base_url", "models",
                    "model_mapping", "group", "group_name", "priority", "weight",
                    "balance", "used_quota", "response_time", "test_time",
                    "provider", "account", "credential", "credentials", "models_list",
                    "upstream_type", "channel_id", "enabled"}]
                if not select_cols:
                    select_cols = cols[:20]
                query = f'SELECT {", ".join(chr(34)+c+chr(34) for c in select_cols)} FROM "{actual}" LIMIT 500'
                for row in con.execute(query):
                    item = {k: row[k] for k in row.keys()}
                    channels.append({k: ("<redacted>" if k.lower() in
                                         ("key", "credential", "credentials") and v
                                         else v) for k, v in item.items()})
            out["channels"] = channels
            # Informational only: the panel's conventional port (never used to
            # *invent* an instance — a listening port may host a different panel).
            default_port = {"new-api": 3000, "one-api": 3000,
                            "sub2api": 8080}.get(panel_kind)
            if default_port and _port_listening("127.0.0.1", default_port):
                out["default_port_listening"] = default_port
            return out
        finally:
            con.close()
    except Exception:
        return None


def _detect_panel_kind(lower_tables: dict[str, str]) -> str:
    if "accounts" in lower_tables and "subscriptions" in lower_tables:
        return PanelKind.SUB2API.value
    if "channels" in lower_tables and "abilities" in lower_tables:
        return PanelKind.NEW_API.value
    if "channels" in lower_tables and "tokens" in lower_tables:
        return PanelKind.ONE_API.value
    return PanelKind.UNKNOWN.value


def _parse_env(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in pathlib.Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                out[key] = value
    except Exception:
        pass
    return out


def parse_dsn(dsn: str) -> dict[str, Any] | None:
    """Parse a GORM-style DSN: user:pass@tcp(host:port)/dbname?params"""
    try:
        m = re.match(
            r"(?P<user>[^:]*):(?P<password>[^@]*)@tcp\((?P<host>[^:)]+):(?P<port>\d+)\)/(?P<db>[^?]+)",
            dsn)
        if m:
            return {**m.groupdict(), "dialect": "mysql"}
        if dsn.startswith(("postgres://", "postgresql://")):
            return {"dialect": "postgres", "dsn": dsn}
        if dsn.startswith("file:") or dsn.endswith(".db") or dsn.endswith(".sqlite"):
            return {"dialect": "sqlite", "path": dsn.replace("file:", "").split("?")[0]}
    except Exception:
        pass
    return None


def _parse_compose(path: str) -> dict[str, Any] | None:
    try:
        import yaml
        data = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    services = data.get("services") or {}
    out_services: list[dict[str, Any]] = []
    instances: list[dict[str, Any]] = []
    for name, spec in services.items():
        if not isinstance(spec, dict):
            continue
        image = str(spec.get("image") or "")
        ports = spec.get("ports") or []
        host_ports: list[int] = []
        for p in ports:
            try:
                text = str(p)
                host_part = text.split(":")[-2] if text.count(":") >= 2 else text.split(":")[0]
                host_ports.append(int(host_part))
            except Exception:
                continue
        out_services.append({"name": name, "image": image, "host_ports": host_ports})
        low = (image + " " + name).lower()
        kind = None
        if "sub2api" in low:
            kind = PanelKind.SUB2API.value
        elif "new-api" in low or "newapi" in low:
            kind = PanelKind.NEW_API.value
        elif "one-api" in low or "oneapi" in low:
            kind = PanelKind.ONE_API.value
        if kind and host_ports:
            # NOTE: this parser is pure (no IO): it emits *hints*.  The scan()
            # lane validates the port is actually listening before an instance
            # is created, and records unreachable ones for the operator.
            instances.append({
                "kind": kind,
                "base_url": f"http://127.0.0.1:{host_ports[0]}",
                "source": "compose",
                "confidence": 0.6,
                "title": f"compose:{name}",
                "meta": {"compose_file": path, "image": image, "ports": host_ports},
                "evidence": [{"probe": "docker-compose", "matched": True,
                              "detail": f"{name}: {image}"}],
            })
    return {"services": out_services, "instances": instances}


# --------------------------------------------------------------------------
async def docker_scan(cfg: Config, store: Store | None = None) -> dict[str, Any]:
    """Use the docker CLI (if present) to map containers → ports → volumes."""
    docker = shutil.which("docker")
    if not docker:
        return {"containers": [], "instances": []}
    containers: list[dict[str, Any]] = []
    instances: list[dict[str, Any]] = []
    try:
        proc = await asyncio.create_subprocess_exec(
            docker, "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Ports}}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
    except Exception:
        return {"containers": [], "instances": []}
    for line in stdout.decode("utf-8", "replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        cid, name, image, ports = parts[0], parts[1], parts[2], parts[3]
        # accept every binding form docker prints: 0.0.0.0:8080->8080,
        # 127.0.0.1:8080->8080, [::]:8080->8080
        host_ports: list[int] = []
        for left_port, _container_port in re.findall(
                r"(?:[0-9.]+|\[[^\]]+\]):(\d+)->(\d+)", ports):
            host_ports.append(int(left_port))
        if not host_ports:
            host_ports = [int(m) for m in re.findall(r"(?:^|\s)(\d+)->", ports)]
        host_ports = sorted(set(host_ports))
        entry: dict[str, Any] = {"id": cid[:12], "name": name, "image": image,
                                 "host_ports": host_ports, "ports": ports}
        # inspect for volumes / env
        try:
            proc = await asyncio.create_subprocess_exec(
                docker, "inspect", cid, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            payload = json.loads(stdout.decode("utf-8", "replace"))
            if isinstance(payload, list) and payload:
                spec = payload[0]
                mounts = [m.get("Source") for m in (spec.get("Mounts") or [])
                          if m.get("Source")]
                envs = [e for e in (spec.get("Config", {}).get("Env") or [])
                        if e.split("=")[0].startswith(ENV_KEYS_OF_INTEREST)]
                entry["mounts"] = mounts
                entry["env_keys"] = sorted({e.split("=")[0] for e in envs})
                entry["cmd"] = spec.get("Config", {}).get("Cmd")
        except Exception:
            pass
        containers.append(entry)
        kind = _panel_kind_from(image, name)
        # Only the panel's own published port counts, and it must answer with the
        # panel's HTTP shape (a DB/cache container must never become an instance).
        panel_port = None
        for port in host_ports:
            if _http_panel_check(f"http://127.0.0.1:{port}", kind or ""):
                panel_port = port
                break
        if kind and panel_port:
            instances.append({
                "kind": kind,
                "base_url": f"http://127.0.0.1:{panel_port}",
                "source": "docker",
                "confidence": 0.75,
                "title": f"docker:{name}",
                "meta": {"container": name, "image": image, "ports": host_ports,
                         "mounts": entry.get("mounts", [])},
                "evidence": [{"probe": "docker ps", "matched": True,
                              "detail": f"{name} {image} ports={ports}"}],
            })
    if store is not None:
        for inst in instances:
            try:
                store.upsert_instance(
                    kind=inst["kind"], base_url=inst["base_url"],
                    title=inst.get("title", ""), version="", source="docker",
                    confidence=inst["confidence"], evidence=inst["evidence"],
                    meta=inst["meta"])
            except Exception:
                pass
    return {"containers": containers, "instances": instances}


def find_panel_db_roots(cfg: Config) -> list[str]:
    """Quick helper used by tests/diagnostics: list candidate DB paths."""
    report = scan(cfg, None, None)
    return [d["path"] for d in report.get("databases", [])]


# --------------------------------------------------------------------------
# sub2api: PostgreSQL-only panel.  Its config.yaml (documented lookup order:
# $CONFIG_FILE -> $DATA_DIR/config.yaml -> /app/data/config.yaml ->
# ./config.yaml -> ./config/config.yaml -> /etc/sub2api/config.yaml) holds the
# database DSN and the server port; that is what same-machine discovery reads.
SUB2API_CONFIG_PATHS = [
    "./config.yaml",
    "./config/config.yaml",
    "/etc/sub2api/config.yaml",
    "/app/data/config.yaml",
    "/opt/sub2api/data/config.yaml",
]


def find_sub2api_configs(extra_roots: list[str] | None = None) -> list[pathlib.Path]:
    candidates: list[pathlib.Path] = []
    for env_key in ("CONFIG_FILE", "DATA_DIR"):
        raw = os.environ.get(env_key)
        if not raw:
            continue
        p = pathlib.Path(raw)
        candidates.append(p if p.suffix in (".yaml", ".yml") else p / "config.yaml")
    candidates += [pathlib.Path(p) for p in SUB2API_CONFIG_PATHS]
    for root in (extra_roots or []):
        candidates.append(pathlib.Path(root) / "config.yaml")
    out: list[pathlib.Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
            if resolved.exists() and str(resolved) not in seen:
                seen.add(str(resolved))
                out.append(resolved)
        except Exception:
            continue
    return out


def parse_sub2api_config(path: str) -> dict[str, Any]:
    """Parse a sub2api config.yaml -> database DSN / server port / redis."""
    try:
        import yaml
        data = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8",
                                                          errors="replace")) or {}
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {"path": path}
    db = data.get("database")
    if isinstance(db, dict):
        host = db.get("host") or db.get("hostname") or "localhost"
        port = db.get("port") or 5432
        user = db.get("user") or db.get("username") or "postgres"
        password = db.get("password") or ""
        name = db.get("dbname") or db.get("database") or db.get("name") or "sub2api"
        sslmode = db.get("sslmode") or db.get("ssl_mode")
        dsn = f"postgresql://{user}:{password}@{host}:{port}/{name}"
        if sslmode:
            dsn += f"?sslmode={sslmode}"
        out["pg_dsn"] = dsn
        out["database"] = {"host": host, "port": port, "name": name, "user": user}
    server = data.get("server")
    if isinstance(server, dict):
        out["server_port"] = server.get("port") or server.get("bind_port")
    redis = data.get("redis")
    if isinstance(redis, dict):
        out["redis_host"] = redis.get("host") or redis.get("addr")
    return out


def scan_sub2api_configs(extra_roots: list[str] | None = None) -> list[dict[str, Any]]:
    """Locate sub2api installs by config file (no HTTP needed)."""
    found: list[dict[str, Any]] = []
    for path in find_sub2api_configs(extra_roots):
        parsed = parse_sub2api_config(str(path))
        if parsed.get("pg_dsn") or parsed.get("server_port"):
            found.append(parsed)
            continue
        # last resort: a config.yaml that literally mentions sub2api
        try:
            text = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")[:4000]
            if "sub2api" in text.lower():
                found.append({"path": str(path), "note": "mentions sub2api"})
        except Exception:
            continue
    return found


# --------------------------------------------------------------------------
# new-api pricing lives in the `options` key/value table (JSON values).  This
# is the authoritative pricing snapshot for a same-machine deployment: it
# includes admin overrides and works when /api/ratio_config is disabled.
_OPTION_TO_PRICING = {
    "ModelRatio": "model_ratios",
    "ModelPrice": "model_prices",
    "CompletionRatio": "completion_ratios",
    "CacheRatio": "cache_ratios",
    "CreateCacheRatio": "create_cache_ratios",
    "GroupRatio": "group_ratios",
}


def read_newapi_options(db_path: str) -> dict[str, Any]:
    """Read billing ratios from a new-api / one-api SQLite database."""
    out: dict[str, Any] = {}
    try:
        con = sqlite3.connect(f"file:{pathlib.Path(db_path).as_posix()}?mode=ro",
                              uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            tables = {r[0].lower() for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "options" not in tables:
                return {}
            for row in con.execute("SELECT key, value FROM options"):
                key = str(row["key"])
                value = row["value"]
                if key in _OPTION_TO_PRICING:
                    try:
                        parsed = json.loads(value)
                        if isinstance(parsed, dict):
                            out[_OPTION_TO_PRICING[key]] = parsed
                    except Exception:
                        continue
                elif key == "QuotaPerUnit":
                    try:
                        out["quota_per_unit"] = float(value)
                    except Exception:
                        pass
            if out:
                out["source"] = "new-api:options-table"
        finally:
            con.close()
    except Exception:
        return {}
    return out


def read_panel_logs(db_path: str, limit: int = 500,
                    since_ts: float = 0) -> list[dict[str, Any]]:
    """Read billing logs directly from the panel DB (fallback when the HTTP
    API needs privileges we do not have).

    Returns rows normalised to the shape the billing check expects, including
    the per-log ratio fields new-api stores inside ``logs.other``.
    """
    rows: list[dict[str, Any]] = []
    try:
        con = sqlite3.connect(f"file:{pathlib.Path(db_path).as_posix()}?mode=ro",
                              uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            tables = {r[0].lower() for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "logs" not in tables:
                return []
            columns = [r[1] for r in con.execute('PRAGMA table_info("logs")')]
            colset = {c.lower() for c in columns}
            query = 'SELECT * FROM "logs"'
            params: tuple = ()
            if since_ts and "created_at" in colset:
                query += " WHERE created_at >= ?"
                params = (int(since_ts),)
            query += " ORDER BY id DESC LIMIT ?"
            params = (*params, limit)
            for row in con.execute(query, params):
                item = {k: row[k] for k in row.keys()}
                other = item.get("other")
                if isinstance(other, str):
                    try:
                        other = json.loads(other)
                    except Exception:
                        other = {}
                other = other if isinstance(other, dict) else {}
                rows.append({
                    "created_at": item.get("created_at"),
                    "model": item.get("model_name") or item.get("model"),
                    "quota": item.get("quota") or 0,
                    "prompt_tokens": item.get("prompt_tokens"),
                    "completion_tokens": item.get("completion_tokens"),
                    "cached_tokens": other.get("cache_tokens") or other.get("cached_tokens"),
                    "cache_creation_tokens": other.get("cache_creation_tokens"),
                    "channel_id": item.get("channel"),
                    "channel_name": item.get("channel_name"),
                    "token_name": item.get("token_name"),
                    "is_error": bool(other.get("is_error")),
                    "use_time": item.get("use_time"),
                    "ratios": {k: v for k, v in other.items()
                               if k.endswith("ratio") or k.endswith("price")},
                    "raw": item,
                })
        finally:
            con.close()
    except Exception:
        return []
    return rows


def _port_of_url(url: str) -> int | None:
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.port:
            return int(parsed.port)
        return 443 if parsed.scheme == "https" else 80
    except Exception:
        return None


def link_databases_to_instances(store: Store, databases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach discovered panel databases to same-kind instances.

    The DB path is what unlocks the *no-credential* audit paths (pricing from
    the `options` table, logs with per-entry ratios).  Linking — instead of
    creating an instance — avoids pointing at a port that hosts another panel.

    Returns the list of links actually made.
    """
    links: list[dict[str, Any]] = []
    try:
        instances = store.list_instances()
    except Exception:
        return links
    for info in databases:
        kind = str(info.get("panel_kind") or "")
        if kind in ("", "unknown") or not info.get("channels"):
            continue
        candidates = [i for i in instances
                      if str(i.get("kind") or "") == kind
                      or (kind == "one-api" and i.get("kind") == "new-api")
                      or (kind == "new-api" and i.get("kind") == "one-api")]
        if len(candidates) != 1:
            continue  # ambiguous or absent -> leave it to the operator
        instance = candidates[0]
        meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
        if meta.get("db_path"):
            continue
        meta["db_path"] = info["path"]
        meta["db_channel_count"] = len(info.get("channels") or [])
        try:
            store.upsert_instance(
                kind=instance.get("kind", "unknown"), base_url=instance["base_url"],
                title=instance.get("title", ""), version=instance.get("version", ""),
                source=instance.get("source", "file"),
                confidence=instance.get("confidence", 0.5),
                evidence=instance.get("evidence", []), meta=meta)
            links.append({"instance_id": instance["id"], "db_path": info["path"],
                          "kind": kind, "channels": len(info.get("channels") or [])})
        except Exception:
            continue
    return links


def link_configs_to_instances(store: Store, configs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach a panel config.yaml (DSN / pricing path) to the instance it belongs to.

    Safety rules (a wrong DSN would poison the billing audit):
    * a config inside one of an instance's docker bind-mounts wins outright;
    * otherwise attach only when exactly ONE config candidate matches the
      instance's kind and listening port — ambiguous candidates are reported
      for manual selection instead of being guessed.
    """
    links: list[dict[str, Any]] = []
    try:
        instances = store.list_instances()
    except Exception:
        return links
    for instance in instances:
        meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
        if meta.get("config_path") or meta.get("pg_dsn"):
            continue
        kind = str(instance.get("kind") or "")
        port = _port_of_url(instance.get("base_url") or "")
        mounts = [str(m) for m in (meta.get("mounts") or []) if m]
        chosen: dict[str, Any] | None = None
        via_mount = False
        # Strongest and cheapest: the container's own bind mount.  If the panel
        # runs in Docker we know exactly where it keeps its data directory.
        for mount in mounts:
            for probe in (pathlib.Path(mount) / "config.yaml",
                          pathlib.Path(mount) / "data" / "config.yaml"):
                try:
                    if probe.is_file() and _looks_like_panel_config(_safe_read(str(probe))):
                        parsed = parse_sub2api_config(str(probe))
                        if parsed.get("pg_dsn"):
                            chosen = {"path": str(probe),
                                      "server_port": parsed.get("server_port"),
                                      "database": parsed.get("database"),
                                      "pg_dsn": parsed.get("pg_dsn")}
                            via_mount = True
                            break
                except Exception:
                    continue
            if chosen:
                break
        for config in ([] if chosen else configs):
            path = os.path.normcase(os.path.abspath(str(config.get("path"))))
            for mount in mounts:
                mount_key = os.path.normcase(os.path.abspath(mount))
                if path.startswith(mount_key + os.sep) or path == mount_key:
                    chosen, via_mount = config, True
                    break
            if chosen:
                break
        if chosen is None:
            candidates = [c for c in configs
                          if str(c.get("server_port") or 8080) == str(port or 8080)]
            if len(candidates) == 1:
                chosen = candidates[0]
            elif len(candidates) > 1:
                links.append({"instance_id": instance["id"], "attached": False,
                              "reason": "ambiguous_config_candidates",
                              "candidates": [c["path"] for c in candidates]})
                continue
        if chosen is None:
            continue
        meta = dict(meta)
        meta["config_path"] = chosen["path"]
        meta["pg_dsn"] = chosen.get("pg_dsn") or ""
        meta["config_database"] = chosen.get("database") or {}
        if via_mount:
            meta["config_via"] = "docker-mount"
        try:
            store.upsert_instance(
                kind=kind, base_url=instance["base_url"],
                title=instance.get("title", ""), version=instance.get("version", ""),
                source=instance.get("source", "file"),
                confidence=instance.get("confidence", 0.5),
                evidence=instance.get("evidence", []), meta=meta)
            links.append({"instance_id": instance["id"], "attached": True,
                          "config_path": chosen["path"], "via_mount": via_mount})
        except Exception:
            continue
    return links


def read_panel_channel_credentials(db_path: str) -> list[dict[str, Any]]:
    """new-api/one-api channels WITH their upstream key (same-machine only).

    Like ``_read_panel_db`` but keeps ``key`` so upstream-direct detection can
    run.  Callers must mask the value before showing it to any UI/API.
    """
    out: list[dict[str, Any]] = []
    try:
        con = sqlite3.connect(f"file:{pathlib.Path(db_path).as_posix()}?mode=ro",
                              uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            tables = {r[0].lower(): r[0] for r in
                      con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            actual = tables.get("channels")
            if not actual:
                return []
            cols = [r[1] for r in con.execute('PRAGMA table_info("' + actual + '")')]
            select = [c for c in cols if c.lower() in {
                "id", "name", "type", "status", "key", "base_url", "models",
                "group", "group_name", "priority", "weight", "model_mapping"}]
            if not select:
                return []
            query = ("SELECT " + ", ".join('"' + c + '"' for c in select)
                     + ' FROM "' + actual + '" LIMIT 1000')
            for row in con.execute(query):
                item = {k: row[k] for k in row.keys()}
                models: list[str] = []
                raw_models = item.get("models")
                if isinstance(raw_models, str) and raw_models:
                    models = [m.strip() for m in raw_models.split(",") if m.strip()]
                out.append({
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "platform": str(item.get("type") or ""),
                    "type": str(item.get("type") or ""),
                    "status": str(item.get("status") or ""),
                    "base_url": str(item.get("base_url") or ""),
                    "models": models,
                    "credentials": {"api_key": str(item.get("key") or ""),
                                    "base_url": str(item.get("base_url") or "")},
                    "extra": {"weight": item.get("weight"),
                              "priority": item.get("priority"),
                              "group": item.get("group") or item.get("group_name"),
                              "model_mapping": item.get("model_mapping")},
                })
        finally:
            con.close()
    except Exception:
        return []
    return out
