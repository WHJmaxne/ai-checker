"""Layered configuration.

Precedence (low -> high):
    built-in defaults  ->  config.yaml  ->  environment variables (AICHECKER_*)

Only a small, well-known set of keys is modelled as dataclasses; the whole
raw dict is kept for pluggable sections (banks, thresholds).
"""
from __future__ import annotations

import os
import pathlib
from copy import deepcopy
from typing import Any

import yaml

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"

DEFAULTS: dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",
        "port": 8787,
        # Optional bearer token required for /api/* when set (protects the panel).
        "api_token": "",
        # URL prefix when the app sits behind a reverse proxy (e.g. "/checker").
        # Empty for a root deployment. The proxy must strip the prefix; this
        # value is only used to build links the browser is expected to follow.
        "base_path": "",
    },
    "storage": {
        # SQLite file for runs / findings / results.
        "db_path": "data/aichecker.db",
        # Directory for raw evidence dumps (keep for audit; see retention).
        "evidence_dir": "data/evidence",
        "evidence_retention_days": 30,
    },
    "discovery": {
        "enabled": True,
        "scan_localhost": True,
        "scan_hosts": ["127.0.0.1"],
        # Common panel ports first (new-api 3000, one-api 3000, sub2api 8080/3001...)
        "candidate_ports": [
            3000, 3001, 8080, 8000, 8081, 8888, 9000, 9090, 5000, 5001,
            7000, 7001, 4000, 4001, 10086, 2087, 3002, 3003, 8181, 8787,
        ],
        "full_port_scan": False,
        "port_scan_timeout_ms": 350,
        "port_scan_concurrency": 128,
        "http_timeout_ms": 4000,
        # Inspect local files (sqlite DBs, .env, docker-compose) for same-machine panels.
        "scan_local_files": True,
        "extra_scan_roots": [],
        "read_panel_databases": True,
        "docker_inspect": True,
        "max_file_scan_seconds": 25,
    },
    "engine": {
        "max_concurrency": 4,
        "request_timeout_s": 120,
        "stream_timeout_s": 180,
        # Extra attempts per probe on transient failures (5xx / 429 / timeout /
        # network). Each attempt is recorded and counted against the budget.
        "retries": 2,
        "retry_backoff_s": 1.5,
        # Run watchdog: stop early instead of burning the whole budget on a dead
        # relay or a rejected key. Remaining checks are reported as not-run.
        # The streak counts *probes* (each already retried) rather than wire
        # attempts, so one hiccuping probe cannot end a run by itself.
        "abort_after_upstream_failures": 6,
        "abort_after_auth_failures": 3,
        # After a trip, first send bounded canary probes before declaring the
        # relay dead: a gateway/proxy 502 usually clears within seconds, and a
        # recovered upstream lets the interrupted check and the remaining
        # checks continue instead of being reported as "未执行".
        "upstream_recovery_attempts": 2,
        "upstream_recovery_wait_s": 5.0,
        "upstream_max_recoveries": 3,
        # When an environment proxy (HTTP(S)_PROXY) rejects the tunnel or keeps
        # answering gateway errors while the relay is reachable directly,
        # bypass the proxy for the rest of the run. Set false to require it.
        "proxy_fallback_direct": True,
        # Cooldown after a direct bypass attempt also failed, so a genuine
        # outage does not pay a doomed direct connection on every probe.
        "proxy_direct_retry_cooldown_s": 180.0,
        # Per-run hard cap on upstream requests (safety against runaway cost).
        "max_requests_per_run": 80,
        "max_tokens_per_run": 400000,
        "store_raw_evidence": True,
        "evidence_excerpt_chars": 4000,
        # Outbound User-Agent for probe traffic. Probes already nonce-randomise
        # their payloads; a custom UA further reduces "probe fingerprinting".
        "user_agent": "Mozilla/5.0 (compatible; API-Client/1.0)",
    },
    "adapters": {
        # Which lane to try first when both are available:
        #   db_first (default) : read the panel database read-only (only lane that
        #                        yields upstream keys; unaffected by admin gates)
        #   api_first          : use the panel's HTTP API first (reflects runtime
        #                        state such as balance/auto-disable), DB as fallback
        "preference": "db_first",
    },
    "scheduling": {
        "enabled": False,
        "interval_minutes": 60,
    },
    "checks": {
        # Per-check switches. `enabled: false` removes the check from default
        # runs and reports it as skipped when explicitly requested.
        # Core suite: 指纹 / 注入 / token / 缓存 / 能力.
        "fingerprint": {"enabled": True},
        "injection": {"enabled": True, "system_prompt_probe": True},
        "token_audit": {
            "enabled": True,
            # Cache read/write continuity is owned by the `cache` check; turn
            # this on to duplicate those probes inside token_audit as well.
            "cache_probe": False,
        },
        "cache": {"enabled": True},
        "iq": {"enabled": True},
        # Extended suite (opt-in via the `full` preset or an explicit suite).
        "identity": {"enabled": True},
        "dilution": {"enabled": True},
        "consistency": {"enabled": True},
        "protocol_attestation": {"enabled": True},
        "context_integrity": {"enabled": True},
        "reasoning": {"enabled": True},
        "tools": {"enabled": True},
        "web": {"enabled": True},
        "knowledge": {"enabled": True},
        "token_inflation": {"enabled": True},
        "thinking": {"enabled": True},
        "deepseek_official": {"enabled": True},
        "kimi_kvv": {"enabled": True},
        "vision": {"enabled": True},
        "pelican": {"enabled": True, "max_tokens": 16384},
    },
    "thresholds": {
        # Token accounting tolerance (fraction of local token count).
        "token_delta_tolerance": 0.12,
        # IQ: fraction of expected accuracy for the declared model tier that
        # still passes; below -> dilution suspicion.
        "iq_ratio_warn": 0.85,
        "iq_ratio_fail": 0.6,
        # Cache: minimum prefix length (tokens) before cache claims are plausible.
        "cache_min_prefix_tokens": 1024,
        # Repeated-sampling distribution test: samples per prompt.
        "distribution_samples": 40,
        # Significance level for statistical checks (two-sided).
        "alpha": 0.05,
        # Minimum confidence for a probe to be trusted.
        "min_probe_confidence": 0.55,
    },
    "judge": {
        # Optional LLM judge for open-ended grading. When empty, only
        # deterministic graders run (recommended for neutrality).
        "enabled": False,
        "base_url": "",
        "api_key": "",
        "model": "",
    },
}

_ENV_MAP = {
    "AICHECKER_HOST": ("server", "host"),
    "AICHECKER_PORT": ("server", "port"),
    "AICHECKER_API_TOKEN": ("server", "api_token"),
    "AICHECKER_BASE_PATH": ("server", "base_path"),
    "AICHECKER_DB": ("storage", "db_path"),
    "AICHECKER_MAX_CONCURRENCY": ("engine", "max_concurrency"),
    "AICHECKER_JUDGE_BASE_URL": ("judge", "base_url"),
    "AICHECKER_JUDGE_KEY": ("judge", "api_key"),
    "AICHECKER_JUDGE_MODEL": ("judge", "model"),
    "AICHECKER_ADAPTER_PREFERENCE": ("adapters", "preference"),
}


def _deep_merge(base: dict, overlay: dict) -> dict:
    out = deepcopy(base)
    for key, value in (overlay or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _coerce(value: str, template: Any) -> Any:
    if isinstance(template, bool):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(template, int):
        try:
            return int(value)
        except ValueError:
            return template
    if isinstance(template, float):
        try:
            return float(value)
        except ValueError:
            return template
    return value


class Config:
    def __init__(self, data: dict[str, Any], path: pathlib.Path | None = None):
        self.data = data
        self.path = path

    # -- access ---------------------------------------------------------
    def get(self, *keys: str, default: Any = None) -> Any:
        node: Any = self.data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def section(self, name: str) -> dict[str, Any]:
        value = self.data.get(name)
        return value if isinstance(value, dict) else {}

    # -- derived paths --------------------------------------------------
    @property
    def data_dir(self) -> pathlib.Path:
        return PROJECT_ROOT / "data"

    @property
    def db_path(self) -> pathlib.Path:
        raw = self.get("storage", "db_path", default="data/aichecker.db")
        p = pathlib.Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p

    @property
    def base_path(self) -> str:
        """Normalised URL prefix for sub-path deployments.

        Returns "" for a root deployment, otherwise "/<segment>..." with no
        leading/trailing duplication (``checker``, ``/checker`` and
        ``/checker/`` all normalise to ``/checker``).
        """
        raw = str(self.get("server", "base_path", default="") or "").strip()
        if not raw or raw == "/":
            return ""
        return "/" + raw.strip("/")

    @property
    def evidence_dir(self) -> pathlib.Path:
        raw = self.get("storage", "evidence_dir", default="data/evidence")
        p = pathlib.Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)

    def save(self) -> None:
        path = self.path or DEFAULT_CONFIG_PATH
        path.write_text(
            yaml.safe_dump(self.data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )


_CACHED: Config | None = None


def load_config(path: str | os.PathLike | None = None, reload: bool = False) -> Config:
    """Load config with defaults + YAML + env overrides."""
    global _CACHED
    if _CACHED is not None and not reload and path is None:
        return _CACHED

    cfg_path = pathlib.Path(path) if path else DEFAULT_CONFIG_PATH
    overlay: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                overlay = loaded
        except Exception:
            overlay = {}

    merged = _deep_merge(DEFAULTS, overlay)
    for env_key, (section, key) in _ENV_MAP.items():
        raw = os.environ.get(env_key)
        if raw is not None and raw != "":
            template = DEFAULTS.get(section, {}).get(key)
            merged.setdefault(section, {})[key] = _coerce(raw, template)

    cfg = Config(merged, cfg_path if cfg_path.exists() else None)
    if path is None:
        _CACHED = cfg
    return cfg
