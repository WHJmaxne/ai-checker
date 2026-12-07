"""Chanshui-compatible report projection for current and historical runs.

The projection follows Chanshui's documented public report vocabulary while
keeping the existing score-free API unchanged. It is an independent adapter;
no Chanshui implementation code is included here.
"""
from __future__ import annotations

import json
from typing import Any

from ..checks.base import RETIRED_CHECK_IDS
from .reporting import _enum_value, _model_dict, _secret, public_result, public_run
from .chanshui_scoring import section_points

SECTION_WEIGHTS = {
    "fingerprint": 36,
    "iq": 24,
    "vision": 15,
    "injection": 13,
    "tools": 10,
    "web": 8,
    "thinking": 7,
    "cache": 5,
    "strictness": 8,
    "deep": 10,
    "forcecache": 5,
    "deepseek_official": 10,
    "kimi_kvv": 10,
}
SECTION_LABELS = {
    "fingerprint": "模型指纹",
    "iq": "推理能力",
    "vision": "视觉能力",
    "injection": "注入规模",
    "tools": "工具调用",
    "web": "联网搜索",
    "thinking": "思考能力",
    "cache": "缓存",
    "strictness": "Claude 严格度",
    "deep": "Claude 深度思考",
    "forcecache": "强制缓存",
    "deepseek_official": "DeepSeek 兼容性",
    "kimi_kvv": "Kimi KVV 兼容性",
}


def _safe(value: Any) -> Any:
    """Redact credentials while retaining the reference report's score fields."""
    value = _model_dict(value)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, child in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in {
                "authorization", "api_key", "apikey", "api_token", "bearer_token",
                "admin_key", "access_token", "refresh_token", "cookie",
                "set_cookie", "password", "secret", "token", "client_secret",
            } or normalized.endswith(("_api_key", "_access_token", "_refresh_token", "_secret")):
                result[str(key)] = "<redacted>"
            elif normalized in {"image_png", "image_base64", "image_data", "inline_image"}:
                continue
            else:
                result[str(key)] = _safe(child)
        return result
    if isinstance(value, (list, tuple)):
        return [_safe(item) for item in value]
    if isinstance(value, str):
        return _secret(value)
    if hasattr(value, "value"):
        return value.value
    return value


def _result_dict(value: Any) -> dict[str, Any]:
    raw = _model_dict(value)
    return raw if isinstance(raw, dict) else {}


def _stream_integrity(results: dict[str, dict[str, Any]], selected: set[str],
                      probes: list[Any]) -> tuple[bool, bool | None]:
    """Use an observed terminator, never text/chunk counts or check status.

    Reference question probes stream; their local equivalent is the IQ suite.
    Also accept an explicitly selected stream check and actual streamed probes.
    Historical payloads without completion evidence remain unknown.
    """
    applicable = bool(selected & {"stream", "iq"})
    for item in probes:
        row = _result_dict(item)
        payload = row.get("payload") or row.get("request") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        purpose = str(row.get("purpose") or payload.get("purpose") or "")
        if (purpose.split(":", 1)[0] in RETIRED_CHECK_IDS | {"pelican"}
                or str(row.get("check_id")) in RETIRED_CHECK_IDS | {"pelican"}):
            # Artifact generation and retired audit probes are not evidence of
            # the channel's stream/interface integrity.
            continue
        evidence = payload.get("stream_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        streamed = (payload.get("stream") is True or bool(evidence)
                    or isinstance(row.get("stream_complete"), bool)
                    or isinstance(row.get("stream_done"), bool))
        if not streamed:
            continue
        applicable = True
        # Like the reference, unavailable/error requests do not decide integrity.
        if row.get("ok") not in (True, 1) or row.get("error"):
            continue
        for value in (evidence.get("complete"), row.get("stream_complete"),
                      evidence.get("done"), row.get("stream_done")):
            if isinstance(value, bool):
                return True, value
    stream = results.get("stream", {})
    deepseek = results.get("deepseek_official", {})
    details = deepseek.get("checks")
    sse = details.get("sse_wire", {}) if isinstance(details, dict) else {}
    for detail in (stream, sse):
        if not isinstance(detail, dict) or not detail:
            continue
        applicable = True
        if detail.get("response_ok") is False or detail.get("error"):
            continue
        for key in ("stream_complete", "done_observed"):
            if isinstance(detail.get(key), bool):
                return True, detail[key]
    return applicable, None


def _integrity_report(results: dict[str, dict[str, Any]], model: str,
                      protocol: str | None, selected: set[str],
                      probes: list[Any] | None = None) -> dict[str, Any]:
    """Project the reference interface-integrity score from observed evidence."""
    checks = {
        key: value for key, value in results.items()
    }
    injection = checks.get("injection", {})
    injection_metrics = injection.get("metrics") if isinstance(injection.get("metrics"), dict) else injection
    injection_estimate = injection_metrics.get("reference_injection")
    injection_signal = (int(injection_estimate.get("score") or 0), 10,
                        "injection" in selected, True) if (
        "injection" in selected and isinstance(injection_estimate, dict)
        and injection_estimate.get("reliable") is True
    ) else (0, 10, "injection" in selected, False)

    cache = checks.get("cache", {})
    cache_metrics = cache.get("metrics") if isinstance(cache.get("metrics"), dict) else cache
    continuity = str(cache_metrics.get("continuity") or "unknown")
    cache_known = continuity in {"confirmed", "inconsistent", "write_without_read"}
    cache_signal = (1 if continuity == "confirmed" else 0, 1,
                    "cache" in selected and "cache" in checks, cache_known)

    tools = checks.get("tools", {})
    tool_metrics = tools.get("metrics") if isinstance(tools.get("metrics"), dict) else tools
    tool_verdict = str(tool_metrics.get("tool_verdict") or "")
    tool_known = tool_verdict in {"pass", "invalid_call", "missing_or_multiple", "confirmation_failed"}
    tools_signal = (1 if tool_verdict == "pass" else 0, 1,
                    "tools" in selected and "tools" in checks, tool_known)

    web = checks.get("web", {})
    web_metrics = web.get("metrics") if isinstance(web.get("metrics"), dict) else web
    web_protocol = str(web_metrics.get("protocol") or protocol or "")
    web_unsupported = web_metrics.get("availability") == "unknown_no_standardized_browsing_interface"
    web_pass = web_metrics.get("web_search_completed") is True and bool(web_metrics.get("search_urls"))
    web_known = web_unsupported or web_pass or web_metrics.get("evidence_state") == "missing_execution_or_sources"
    web_applicable = not web_unsupported and ("web" in checks)

    thinking = checks.get("thinking", {})
    thinking_metrics = thinking.get("metrics") if isinstance(thinking.get("metrics"), dict) else thinking
    claude = ("claude" in model.casefold() or (protocol or "") == "anthropic_messages")
    thinking_applies = claude and "thinking" in selected
    thinking_max = int(thinking_metrics.get("max_score") or 5)
    thinking_score = thinking_metrics.get("score")
    thinking_known = thinking_applies and isinstance(thinking_score, (int, float))

    stream_applicable, stream_complete = _stream_integrity(checks, selected, probes or [])
    stream_known = stream_complete is not None
    signals = [
        {"key": "injection", "label": "注入大小", "weight": 20,
         "applicable": injection_signal[2], "known": injection_signal[3],
         "points": injection_signal[0] if injection_signal[3] else None,
         "max_points": injection_signal[1],
         "reason": "两次独立请求的线性估计"},
        {"key": "cache", "label": "缓存读写", "weight": 20,
         "applicable": "cache" in checks, "known": cache_known,
         "points": cache_signal[0] if cache_known else None, "max_points": 1,
         "reason": "串行缓存读写连续性"},
        {"key": "tools", "label": "工具调用", "weight": 20,
         "applicable": "tools" in checks, "known": tool_known,
         "points": tools_signal[0] if tool_known else None, "max_points": 1,
         "reason": "结构化调用与结果回传"},
        {"key": "web", "label": "联网证据", "weight": 15,
         "applicable": web_applicable,
         "known": web_applicable and web_known,
         "points": (1 if web_pass else 0) if web_applicable and web_known else None,
         "max_points": 1, "reason": "显式搜索执行与来源 URL"},
        {"key": "stream", "label": "流式完整性", "weight": 15,
         "applicable": stream_applicable, "known": stream_known,
         "points": int(stream_complete) if stream_known else None, "max_points": 1,
         "reason": ("已观察到流式结束事件" if stream_complete else "流式响应未观察到结束事件")
                   if stream_known else "已选流式检测但缺少原始结束事件证据" if stream_applicable
                   else "未选择流式检测且没有流式观测"},
        {"key": "thinking", "label": "思维链回传", "weight": 10,
         "applicable": claude, "known": thinking_known,
         "points": max(0, min(thinking_max, int(thinking_score))) if thinking_known else None,
         "max_points": thinking_max,
         "reason": "Claude 思考摘要与签名续接"},
    ]
    applicable_weight = sum(row["weight"] for row in signals if row["applicable"])
    available_weight = sum(row["weight"] for row in signals
                           if row["applicable"] and row["known"])
    earned = 0
    for row in signals:
        if not row["applicable"] or not row["known"] or row["max_points"] <= 0:
            continue
        earned += row["weight"] * int(row["points"] or 0) // row["max_points"]
    if available_weight == 0:
        score = None
        status = "unknown"
    else:
        score = round(earned / available_weight * 100)
        status = "complete" if available_weight == applicable_weight else "partial"
    coverage = round(available_weight / applicable_weight * 100, 2) if applicable_weight else 0.0
    return {
        "score": score,
        "coverage": coverage,
        "available_weight": available_weight,
        "applicable_weight": applicable_weight,
        "status": status,
        "reason": "仅对已知适用证据归一化；未知信号降低覆盖率，不直接当作失败。",
        "signals": signals,
    }


def _compatible_status(check_id: str, local_status: str,
                       metrics: dict[str, Any]) -> str:
    if local_status == "skipped":
        return "skipped"
    if check_id == "web" and metrics.get("availability") == "unknown_no_standardized_browsing_interface":
        return "unsupported"
    if check_id == "token_inflation":
        return str(metrics.get("reference_status") or "unknown")
    if check_id in {"deepseek_official", "kimi_kvv"}:
        return str(metrics.get("verdict") or "unknown")
    if check_id == "knowledge":
        return "estimated"
    if check_id == "cache":
        continuity = str(metrics.get("continuity") or "unknown")
        return {"confirmed": "pass", "inconsistent": "mismatch",
                "write_without_read": "mismatch"}.get(continuity, "unknown")
    if check_id == "tools":
        verdict = str(metrics.get("tool_verdict") or "")
        if verdict == "pass":
            return "pass"
        if verdict in {"missing_or_multiple", "invalid_call", "confirmation_failed"}:
            return "fail"
        return "unknown" if local_status in {"inconclusive", "error"} else local_status
    return local_status


def _normalized_coefficients(weights: dict[str, int]) -> dict[str, int]:
    total = sum(weights.values())
    if not total:
        return {}
    raw = {key: weight * 100 / total for key, weight in weights.items()}
    coefficients = {key: int(value) for key, value in raw.items()}
    remainder = 100 - sum(coefficients.values())
    order = sorted(weights, key=lambda key: (
        -(raw[key] - coefficients[key]), -weights[key], list(weights).index(key)
    ))
    for key in order[:remainder]:
        coefficients[key] += 1
    return coefficients


def chanshui_report(
    run: Any,
    results: Any = None,
    probes: Any = None,
    target: Any = None,
) -> dict[str, Any]:
    """Project an AI-checker run into Chanshui's documented report shape.

    The workspace's retention policy remains authoritative, so `expires_at`
    is null rather than claiming Chanshui's 24-hour in-memory retention.
    """
    raw_run = _result_dict(run)
    raw_target = _result_dict(target)
    original_summary = raw_run.get("summary")
    if isinstance(original_summary, str):
        try:
            original_summary = json.loads(original_summary)
        except (TypeError, ValueError):
            original_summary = {}
    original_summary = original_summary if isinstance(original_summary, dict) else {}
    raw_results = results if isinstance(results, (list, tuple)) else original_summary.get("checks", [])
    if not isinstance(raw_results, (list, tuple)):
        raw_results = []
    # Use the same active suite, lifecycle and coverage projection as public_run.
    # Keep raw (non-retired) metrics here for the legacy scored report format.
    raw_run = public_run(raw_run, raw_results)
    summary = raw_run["summary"]
    visible_ids = {str(item.get("check_id")) for item in summary["checks"]}
    raw_results = [item for item in raw_results
                   if str(_result_dict(item).get("check_id")) in visible_ids]

    section_results: dict[str, dict[str, Any]] = {}
    sections: dict[str, Any] = {}
    applicable_weights: dict[str, int] = {}
    points: dict[str, int] = {}
    maximums: dict[str, int] = {}
    score_known: dict[str, bool] = {}
    for item in raw_results:
        raw = _result_dict(item)
        check_id = str(raw.get("check_id") or "")
        if not check_id:
            continue
        if check_id == "cache":
            # Share historical re-evaluation with the score-free report. Old
            # continuity flags and embedded accounting must not decide a new
            # public verdict after the retained rounds have been corrected.
            raw = public_result(raw)
        local_status = str(_enum_value(raw.get("status") or "inconclusive")).lower()
        if check_id == "pelican":
            projected = public_result(raw)
            reason = projected.get("display", {}).get("detail", "")
            section_results[check_id] = {
                **_safe(projected.get("metrics") or {}),
                "status": local_status, "reason": reason,
                "display": projected.get("display") or {},
            }
            sections[check_id] = {"status": local_status, "reason": reason}
            continue
        metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
        status = _compatible_status(check_id, local_status, metrics)
        raw_points, raw_maximum, applicable, known = section_points(
            check_id, raw, local_status, str(raw_target.get("model") or ""))
        score = round(100 * raw_points / raw_maximum) if raw_maximum > 0 and known else None
        score_known[check_id] = known
        safe_metrics = _safe(raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {})
        raw_findings = raw.get("findings") if isinstance(raw.get("findings"), list) else []
        safe_findings = _safe([finding for finding in raw_findings
                               if str(_result_dict(finding).get("check_id"))
                               not in RETIRED_CHECK_IDS])
        section = {
            "status": status,
            "pass": True if status == "pass" else False if status in {"warn", "fail", "error"} else None,
            "reason": _secret(str(raw.get("summary") or raw.get("error") or "")),
            **safe_metrics,
        }
        if score is not None:
            section["score"] = score
            section["max"] = 100
        if safe_findings:
            section["findings"] = safe_findings
        section_results[check_id] = section
        sections[check_id] = {
            "status": status,
            "score": score,
            "max": 100 if score is not None else None,
            "points": raw_points if known else None,
            "max_points": raw_maximum if applicable else None,
            "reason": section["reason"],
        }
        if check_id in SECTION_WEIGHTS and applicable:
            applicable_weights[check_id] = SECTION_WEIGHTS[check_id]
            points[check_id] = raw_points
            maximums[check_id] = raw_maximum

    coefficients = _normalized_coefficients(applicable_weights)
    parts = []
    total_score = 0
    for key, weight in SECTION_WEIGHTS.items():
        applicable = key in applicable_weights
        score = points.get(key, 0)
        maximum = maximums.get(key, 0) if applicable else 0
        coefficient = coefficients.get(key, 0) if applicable else 0
        contribution = 0
        if applicable and maximum > 0 and score_known.get(key, False):
            contribution = coefficient if score == maximum else coefficient * score // maximum
        total_score += contribution
        parts.append({
            "key": key,
            "label": SECTION_LABELS[key],
            "applicable": applicable,
            "known": score_known.get(key, False),
            "points": score,
            "max_points": maximum,
            "weight": weight,
            "coefficient": coefficient,
            "contribution": contribution,
        })

    total = {
        "score": total_score,
        "max": 100 if applicable_weights else 0,
        "parts": parts,
        "reason": "适用检测项按参考权重归一化；未知项保留权重但不计得分。",
    }
    suite_value = raw_run.get("suite")
    if isinstance(suite_value, str):
        try:
            suite_value = json.loads(suite_value)
        except (TypeError, ValueError):
            suite_value = None
    selected = {str(item) for item in suite_value} if isinstance(suite_value, list) else set(section_results)
    verdict: dict[str, Any] = {"sections": sections, "total": total}
    for key in (
        "fingerprint", "injection", "cache", "tools", "web", "knowledge",
        "token_inflation", "thinking", "deepseek_official", "kimi_kvv", "iq", "vision", "pelican",
    ):
        if key in section_results:
            verdict[key] = section_results[key]
    for local_id, public_id in (
        ("dilution", "anticheat"),
        ("protocol_attestation", "protocol"),
        ("token_audit", "usage"),
    ):
        if local_id in section_results:
            verdict[public_id] = section_results[local_id]

    raw_probes = probes if isinstance(probes, (list, tuple)) else []
    probe_rows = []
    for item in raw_probes:
        row = _result_dict(item)
        if not row:
            continue
        probe_rows.append({
            "id": row.get("probe_id") or row.get("id"),
            "name": _secret(str(row.get("purpose") or row.get("probe_id") or "probe")),
            "status": "done" if row.get("ok") else "error",
            "ms": row.get("latency_ms"),
            **({"error": _secret(str(row.get("error")))} if row.get("error") else {}),
        })

    run_status = str(_enum_value(raw_run.get("status") or summary.get("status") or "done")).lower()
    if run_status == "failed":
        run_status = "partial"
    if run_status == "canceled":
        run_status = "cancelled"
    created = raw_run.get("created_at") or raw_run.get("started_at")
    protocol = raw_target.get("protocol")
    if hasattr(protocol, "value"):
        protocol = protocol.value
    model = str(raw_target.get("model") or raw_run.get("model") or "")
    verdict["integrity"] = _integrity_report(section_results, model, protocol, selected, list(raw_probes))
    return {
        "id": raw_run.get("id") or raw_run.get("run_id") or summary.get("run_id"),
        "status": run_status,
        "overall_status": summary["overall_status"],
        "conclusion": summary["conclusion"],
        "coverage": summary["coverage"],
        "suite": raw_run.get("suite", []),
        "cancelled_checks": summary["cancelled_checks"],
        "model": _secret(model),
        "protocol": protocol,
        "created_at": created,
        "expires_at": None,
        "probes": probe_rows,
        "verdict": verdict,
    }


__all__ = ["chanshui_report"]
