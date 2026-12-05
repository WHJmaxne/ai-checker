"""Test-bank loading.

Banks are YAML documents shipped inside the package (``aichecker/banks``)
and can be overridden or extended by user files in ``data/banks/`` of the
same name.  The web UI edits the user layer; the builtin layer stays
immutable so upgrades never destroy custom probes.
"""
from __future__ import annotations

import copy
import pathlib
from typing import Any

import yaml

from ..config import PROJECT_ROOT

PKG_BANKS = pathlib.Path(__file__).resolve().parent.parent / "banks"
USER_BANKS = PROJECT_ROOT / "data" / "banks"

_CACHE: dict[str, dict[str, Any]] = {}


def _read(path: pathlib.Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Merge base with a user overlay.

    Lists of probes merge by ``id``: builtin items are updated in place,
    new user items are appended, and a user item with ``"disabled": true``
    removes the builtin probe of the same id.
    """
    out = copy.deepcopy(base)
    for key, value in overlay.items():
        if key == "probes" and isinstance(value, list):
            existing = {p.get("id"): p for p in out.get("probes", []) if isinstance(p, dict)}
            merged: list[dict[str, Any]] = []
            for probe in out.get("probes", []):
                if not isinstance(probe, dict):
                    continue
                upd = existing.get(probe.get("id"))
                if upd is None:
                    continue
                merged.append(probe)
            seen = {p.get("id") for p in merged}
            for probe in value:
                if not isinstance(probe, dict):
                    continue
                pid = probe.get("id")
                if pid in seen:
                    for i, item in enumerate(merged):
                        if item.get("id") == pid:
                            merged[i] = {**item, **probe}
                    continue
                if probe.get("disabled"):
                    continue
                merged.append(probe)
                seen.add(pid)
            out["probes"] = [p for p in merged if not p.get("disabled")]
        else:
            out[key] = value
    return out


def load_bank(name: str, reload: bool = False) -> dict[str, Any]:
    if name in _CACHE and not reload:
        return _CACHE[name]
    base = _read(PKG_BANKS / f"{name}.yaml")
    user = _read(USER_BANKS / f"{name}.yaml")
    merged = _merge(base, user) if user else base
    merged.setdefault("probes", [])
    _CACHE[name] = merged
    return merged


def save_user_bank(name: str, data: dict[str, Any]) -> pathlib.Path:
    USER_BANKS.mkdir(parents=True, exist_ok=True)
    path = USER_BANKS / f"{name}.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    _CACHE.pop(name, None)
    return path


def bank_summary(name: str) -> dict[str, Any]:
    data = load_bank(name)
    probes = [p for p in data.get("probes", []) if isinstance(p, dict)]
    by_cat: dict[str, int] = {}
    for probe in probes:
        cat = str(probe.get("category") or "uncategorized")
        by_cat[cat] = by_cat.get(cat, 0) + 1
    return {
        "name": name,
        "version": data.get("version"),
        "title": data.get("title", ""),
        "probe_count": len(probes),
        "categories": by_cat,
        "has_user_override": (USER_BANKS / f"{name}.yaml").exists(),
    }


def available_banks() -> list[str]:
    names = {p.stem for p in PKG_BANKS.glob("*.yaml")}
    if USER_BANKS.exists():
        names |= {p.stem for p in USER_BANKS.glob("*.yaml")}
    return sorted(names)
