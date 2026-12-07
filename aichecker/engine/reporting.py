"""Public, score-free and secret-safe projections for run reports."""
from __future__ import annotations

import json
import re
from typing import Any

from ..models import CheckStatus, RunStatus
from ..probes.cache_metrics import cache_accounting
from ..probes.usage import token_count

_SCORE_FIELDS = {
    "score", "overall_score", "risk_grade", "grade", "rating",
    "confidence", "accuracy", "pass_rate", "success_rate",
    "weighted_score", "score_percent", "score_percentage", "weight", "weights",
    "check_weight", "confidence_percent", "confidence_percentage", "accuracy_percent",
}
_SECRET_FIELDS = {
    "authorization", "api_key", "apikey", "admin_key", "adminkey",
    "access_token", "accesstoken", "refresh_token", "refreshtoken",
    "cookie", "set_cookie", "password", "secret", "token",
}
_SCORE_TEXT = re.compile(
    r"(?:综合分|总分|得分|分数|评分|风险分|风险评级|评级|置信度|通过率|准确率|"
    r"overall\s+score|weighted\s+score|confidence|accuracy|pass\s+rate|risk\s+grade)",
    re.IGNORECASE,
)
_PLACEHOLDER = re.compile(r"^(?:<[^>]+>|\$\{[^}]+\}|\{\{[^}]+\}\})$")
_SECRET_TEXT = re.compile(
    r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+|"
    r"\bsk-[A-Za-z0-9_-]{8,}|"
    r"((?:api[_-]?key|admin[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)\s*[:=]\s*[\"']?)[^&\s\"',;}]+|"
    r"(Cookie:\s*)[^\r\n]+"
)


def _model_dict(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        try:
            return value.model_dump(mode="json")
        except TypeError:
            return value.model_dump()
    if hasattr(value, "dict") and callable(value.dict):
        return value.dict()
    return value


def _enum_value(value: Any) -> Any:
    return value.value if hasattr(value, "value") else value


def _secret(value: Any) -> Any:
    if not isinstance(value, str) or _PLACEHOLDER.fullmatch(value.strip()):
        return value

    def mask(match: re.Match[str]) -> str:
        prefix = match.group(1) or match.group(2) or match.group(3) or ""
        if prefix and _PLACEHOLDER.fullmatch(match.group(0)[len(prefix):].strip()):
            return match.group(0)
        return f"{prefix}<redacted>"

    return _SECRET_TEXT.sub(mask, value)


def _secret_field(value: Any) -> Any:
    if isinstance(value, str):
        if _PLACEHOLDER.fullmatch(value.strip()):
            return value
        scrubbed = _secret(value)
        return scrubbed if scrubbed != value else "<redacted>"
    return "<redacted>"


def _normalize_key(key: str) -> str:
    camel = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return re.sub(r"[^a-z0-9]+", "_", camel.lower()).strip("_")


def _is_score_field(key: str) -> bool:
    normalized = _normalize_key(key)
    if normalized in _SCORE_FIELDS:
        return True
    if normalized in {"expected_score", "actual_score"}:
        return False
    return normalized.startswith("score_") or normalized.endswith((
        "_score", "_confidence", "_confidence_pct", "_confidence_percent",
        "_accuracy", "_accuracy_pct", "_accuracy_percent", "_pass_rate",
        "_success_rate",
    ))


def _is_secret_field(normalized: str) -> bool:
    return normalized in _SECRET_FIELDS or normalized.endswith((
        "_api_key", "_admin_key", "_access_token", "_refresh_token",
        "_auth_token", "_secret", "_password",
    ))


def public_report(value: Any) -> Any:
    """Recursively remove report scoring fields and redact secret values.

    Evidence payloads are retained as factual material (including numeric or
    mathematical ``score`` examples); only secret-bearing keys are redacted
    within evidence. Credential placeholders such as ``<set>`` are preserved.
    """
    value = _model_dict(value)

    def clean(item: Any, *, in_evidence: bool = False) -> Any:
        item = _model_dict(item)
        if isinstance(item, dict):
            out: dict[str, Any] = {}
            for raw_key, child in item.items():
                key = str(raw_key)
                normalized = _normalize_key(key)
                grading_spec = normalized == "grade" and isinstance(child, dict) and "type" in child
                if not in_evidence and _is_score_field(key) and not grading_spec:
                    continue
                if _is_secret_field(normalized):
                    out[key] = _secret_field(child)
                    continue
                child_in_evidence = in_evidence or normalized in {"evidence", "probe_evidence"}
                out[key] = clean(child, in_evidence=child_in_evidence)
            return out
        if isinstance(item, (list, tuple)):
            return [clean(child, in_evidence=in_evidence) for child in item]
        if isinstance(item, str):
            return _secret(item)
        if hasattr(item, "value"):
            return item.value
        return item

    return clean(value)


def _status_conclusion(status: Any) -> str:
    value = str(_enum_value(status) or "inconclusive").lower()
    return {
        "pass": "检查通过。",
        "warn": "检测到差异。",
        "fail": "检查发现未通过项。",
        "error": "检查未能完成。",
        "skipped": "检查已跳过。",
        "inconclusive": "结果不足以形成明确结论。",
    }.get(value, "结果不足以形成明确结论。")


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _row(label: str, value: Any, unit: str | None = None,
         status: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {"label": label, "value": value}
    if unit is not None:
        row["unit"] = unit
    if status is not None:
        row["status"] = status
    return row


def _status_text(status: Any) -> str:
    return str(_enum_value(status) or "inconclusive").lower()


def _fingerprint_display(metrics: dict[str, Any], status: str) -> dict[str, Any]:
    if metrics.get("numeric_attribution") is True:
        family_prob = metrics.get("family_prob")
        top_prob = metrics.get("top_prob")
        family = metrics.get("family") or "unknown"
        top_model = metrics.get("top_model") or "unknown"
        value = round(100 * family_prob, 1) if _numeric(family_prob) else None
        return {
            "title": "数值指纹家族归因", "value": value, "unit": "%",
            "label": f"候选家族：{family}",
            "detail": (f"最高型号候选 {top_model}（{round(100 * top_prob, 1)}%）；"
                       f"家族概率 {value}% 。" if value is not None and _numeric(top_prob)
                       else "数值样本不足以形成稳定的候选归因。"),
            "status": status, "estimated": False,
            "rows": [
                _row("候选家族", family),
                _row("家族概率", value, "%", "measured" if value is not None else "unmeasured"),
                _row("最高型号候选", top_model),
                _row("型号概率", round(100 * top_prob, 1) if _numeric(top_prob) else None, "%"),
                _row("可用数值输出", metrics.get("used_outputs"), "组"),
            ],
        }
    probe_rows = metrics.get("probe_results")
    if not isinstance(probe_rows, list):
        probe_rows = metrics.get("probes")
    if isinstance(probe_rows, dict):
        probe_rows = [{"probe_id": key, "state": value} for key, value in probe_rows.items()]
    if not isinstance(probe_rows, list):
        probe_rows = []

    passed = failed = missing = identity = 0
    if probe_rows:
        for probe in probe_rows:
            if not isinstance(probe, dict):
                continue
            category = str(probe.get("category") or "").lower()
            if category in {"self_identity", "identity", "self-report"}:
                identity += 1
                continue
            state = str(probe.get("state") or probe.get("verdict") or "").lower()
            available = probe.get("available", probe.get("ok"))
            if available is False or state in {"missing", "error", "unknown"}:
                missing += 1
            elif probe.get("passed") is True or state in {"pass", "passed", "clear", "match", "true"}:
                passed += 1
            elif probe.get("passed") is False or state in {"false", "fail", "failed", "mismatch"}:
                # A non-available row is missing, not a failed behavioral match.
                if available is True or state in {"false", "fail", "failed", "mismatch"}:
                    failed += 1
                else:
                    missing += 1
            else:
                missing += 1
        valid = passed + failed
        requested = metrics.get("probes_requested")
        planned = (max(0, int(requested) - identity)
                   if _numeric(requested) else valid + missing)
    else:
        completed_ids = metrics.get("completed_probe_ids")
        passed_ids = metrics.get("passed_probe_ids")
        if isinstance(completed_ids, list) and isinstance(passed_ids, list):
            passed_set = set(passed_ids)
            passed = sum(1 for probe_id in completed_ids if probe_id in passed_set)
            valid = len(completed_ids)
            failed = max(0, valid - passed)
            missing_data = metrics.get("missing")
            missing = len(missing_data) if isinstance(missing_data, list) else 0
        else:
            passed_data = metrics.get("pass") or metrics.get("passed") or 0
            false_data = metrics.get("false") or metrics.get("failed") or 0
            missing_data = metrics.get("missing")
            passed = len(passed_data) if isinstance(passed_data, list) else int(passed_data)
            false_count = len(false_data) if isinstance(false_data, list) else int(false_data)
            missing = len(missing_data) if isinstance(missing_data, list) else int(missing_data or 0)
            valid = passed + false_count
            failed = false_count
        requested = metrics.get("probes_requested") or metrics.get("total")
        planned = int(requested) if _numeric(requested) else valid + missing

    planned = max(planned, passed + failed + missing)
    value = round(100 * passed / (passed + failed), 1) if passed + failed else None
    detail = (f"行为匹配 {passed}/{passed + failed} 个有效样本；缺失 {missing} 个不计入匹配率。"
              "身份自述仅作线索，不计入指纹匹配率。")
    return {
        "title": "行为指纹匹配率", "value": value, "unit": "%",
        "label": "行为匹配", "detail": detail, "status": status,
        "estimated": False,
        "rows": [
            _row("通过", passed, "项", status),
            _row("可用未通过", failed, "项", status),
            _row("缺失/未完成", missing, "项", "unmeasured" if missing else status),
            _row("计划样本", planned, "项", status),
        ],
    }


def _injection_display(metrics: dict[str, Any], status: str) -> dict[str, Any]:
    reference = metrics.get("reference_injection")
    reference = reference if isinstance(reference, dict) else {}
    offset = metrics.get("prompt_offset")
    offset = offset if isinstance(offset, dict) else {}
    fixed = offset.get("constant_overhead_tokens")
    measured = offset.get("usable") is True and _numeric(fixed)
    reference_based = False
    slope = offset.get("input_slope") if measured else None
    slope_unit = offset.get("slope_unit") if measured else None
    slope_pct = offset.get("incremental_inflation_pct") if measured else None
    if (not measured and reference.get("reliable") is True
            and _numeric(reference.get("inj"))):
        fixed = float(reference["inj"])
        measured = reference_based = True
        slope = reference.get("slope")
        slope_unit = "token/byte" if _numeric(slope) else None
        slope_pct = None
    legacy_estimate = False
    if not measured and "constant_overhead_tokens" not in offset:
        cases = [case for case in offset.get("cases", []) if isinstance(case, dict)
                 and case.get("ok") is True and _numeric(case.get("local_tokens"))
                 and _numeric(case.get("reported_prompt_tokens"))]
        if len(cases) >= 2:
            low, high = min(cases, key=lambda c: c["local_tokens"]), max(cases, key=lambda c: c["local_tokens"])
            delta = high["local_tokens"] - low["local_tokens"]
            if delta > 0:
                slope = (high["reported_prompt_tokens"] - low["reported_prompt_tokens"]) / delta
                fixed = low["reported_prompt_tokens"] - slope * low["local_tokens"]
                slope_pct = round((slope - 1) * 100, 2)
                measured = legacy_estimate = True
    probes = metrics.get("probes")
    probes = probes if isinstance(probes, list) else []
    confirmed = metrics.get("confirmed")
    if not isinstance(confirmed, list):
        confirmed = [row.get("probe_id") for row in probes
                     if isinstance(row, dict) and row.get("verdict") == "confirmed"]
    missing_rows = [row for row in probes
                    if isinstance(row, dict) and row.get("verdict") == "missing"]
    completed = sum(1 for row in probes if isinstance(row, dict)
                    and row.get("verdict") in {"clear", "warn", "confirmed"})
    missing = len(missing_rows)
    estimated = bool(measured)
    if measured:
        if reference_based and str(reference.get("mode")) == "cache_threshold":
            detail = (f"Claude 缓存首写阈值估计隐藏前缀约 {fixed:.1f} token；"
                      f"首写 {reference.get('threshold', '未知')}，名义门槛 {reference.get('nominal', '未知')}。")
        elif slope_unit == "token/byte" and _numeric(slope):
            detail = (f"约 {fixed:.1f} token 额外上下文，截距估算含协议/模板开销；"
                      f"usage 增量斜率约 {slope:.3f} token/字节。")
        elif fixed >= 0:
            detail = (f"约 {fixed:.1f} token 额外上下文，含协议封装估算；"
                      f"剔除固定偏移后的输入膨胀约 {slope_pct:.2f}%。")
        else:
            detail = (f"拟合截距约 {fixed:.1f} token（负值表示净低报），"
                      f"剔除固定偏移后的输入膨胀约 {slope_pct:.2f}%；不能称为正向注入。")
        if legacy_estimate:
            detail += "由旧报告两档计量粗估，建议重新检测以获得三档校验。"
        if not reference_based and (offset.get("estimated") or offset.get("exact_local_counting") is False):
            detail += "本地分词使用估算，结果仅供参考。"
    elif offset.get("cases"):
        detail = "旧记录或本次数据缺少三档可用 usage，固定额外 token 未测；不把单一偏移当作注入量。"
    else:
        detail = "未取得足够的三档输入 usage 样本，固定额外 token 未测。"
    if reference.get("reliable") and _numeric(reference.get("inj")):
        detail += f" 参考两点总用量法估计约 {reference['inj']:.1f} token。"
    slope_row = (
        _row("输入 usage 斜率", slope, "token/字节", "measured")
        if slope_unit == "token/byte" and _numeric(slope)
        else _row("剔除固定偏移后的输入膨胀", slope_pct, "%",
                  "measured" if slope_pct is not None else "unmeasured")
    )
    return {
        "title": "注入量估算", "value": round(max(0, fixed), 1) if measured else None,
        "unit": "token", "label": "估算注入量", "detail": detail,
        "status": status, "estimated": estimated,
        "rows": [
            _row("恒定额外输入", round(fixed, 1) if measured else None, "token",
                 "measured" if measured else "unmeasured"),
            _row("参考两点估算", reference.get("inj"), "token",
                 "measured" if reference.get("reliable") else "unmeasured"),
            slope_row,
            _row("确认的注入/越界响应", len(confirmed), "项", status),
            _row("完成行为探针", completed, "项", status),
            _row("缺失探针", missing, "项", "unmeasured" if missing else status),
        ],
    }


def _iq_display(metrics: dict[str, Any], status: str) -> dict[str, Any]:
    items = metrics.get("items")
    passed = failed = partial = missing = 0
    if isinstance(items, list) and items:
        for item in items:
            if not isinstance(item, dict):
                continue
            state = str(item.get("state") or "").lower()
            if state == "passed":
                passed += 1
            elif state == "failed":
                failed += 1
            elif state == "partial":
                partial += 1
            else:
                missing += 1
    elif isinstance(metrics.get("by_difficulty"), dict) and metrics["by_difficulty"]:
        # Older runs store aggregate counts, while failed_items is truncated.
        for bucket in metrics["by_difficulty"].values():
            if not isinstance(bucket, dict):
                continue
            total = max(0, int(bucket.get("n") or 0))
            correct = min(total, max(0, int(bucket.get("passed") or 0)))
            passed += correct
            failed += total - correct
        planned_count = metrics.get("items_total")
        if _numeric(planned_count):
            missing = max(0, int(planned_count) - passed - failed)
    else:
        completed_items = metrics.get("completed_items")
        failed_items = metrics.get("failed_items")
        missing_items = metrics.get("missing_items")
        passed = len(completed_items) if isinstance(completed_items, list) else int(metrics.get("passed") or 0)
        failed = len(failed_items) if isinstance(failed_items, list) else int(metrics.get("failed") or 0)
        missing = len(missing_items) if isinstance(missing_items, list) else int(metrics.get("missing") or 0)
    planned_value = metrics.get("items_total")
    planned = int(planned_value) if _numeric(planned_value) else passed + failed + partial + missing
    planned = max(planned, passed + failed + partial + missing)
    valid = passed + failed + partial
    score = metrics.get("score")
    max_score = metrics.get("max_score") or 100
    truncated_value = metrics.get("truncated")
    truncated = int(truncated_value) if _numeric(truncated_value) else 0
    # The score is only shown when most of the paper was actually answered;
    # otherwise "0/100" reads as a capability verdict while the truth is that
    # the answers never arrived.
    scored_enough = valid > 0 and missing <= valid
    if _numeric(score) and _numeric(max_score) and max_score > 0 and scored_enough:
        value = round(100 * score / max_score, 1)
    elif scored_enough:
        value = round(100 * (passed + 0.5 * partial) / valid, 1)
    else:
        value = None
    detail = (f"可判分题答对 {passed}/{valid}，部分得分 {partial}，答错 {failed}；"
              f"完成/计划 {valid}/{planned}，缺项 {missing}"
              + (f"（其中 {truncated} 道输出被截断，reasoning 占满预算）" if truncated else "")
              + "。请求错误、空响应或不可判分项不计作答错。")
    if scored_enough:
        label = "能力得分"
    elif valid:
        label = f"仅 {valid}/{planned} 题作答，不计分"
    else:
        label = f"0/{planned} 题获得作答"
    return {
        "title": "能力得分", "value": value, "unit": "/100" if value is not None else "",
        "label": label, "placeholder": label if value is None else "",
        "detail": detail,
        "status": status, "estimated": False,
        "rows": [
            _row("答对", passed, "项", status),
            _row("部分得分", partial, "项", status),
            _row("可判分答错", failed, "项", status),
            _row("完成/计划", f"{valid}/{planned}", "项", status),
            _row("缺项/未判分", missing, "项", "unmeasured" if missing else status),
        ],
    }


def _token_inflation_display(metrics: dict[str, Any], status: str) -> dict[str, Any]:
    turns = metrics.get("turns") if isinstance(metrics.get("turns"), list) else []
    input_values = [row.get("input_comparison", {}).get("delta_percent")
                    for row in turns if isinstance(row, dict)
                    and isinstance(row.get("input_comparison"), dict)
                    and _numeric(row["input_comparison"].get("delta_percent"))]
    output_values = [row.get("output_comparison", {}).get("delta_percent")
                     for row in turns if isinstance(row, dict)
                     and isinstance(row.get("output_comparison"), dict)
                     and _numeric(row["output_comparison"].get("delta_percent"))]
    input_pct = round(sum(input_values) / len(input_values), 2) if input_values else None
    output_pct = round(sum(output_values) / len(output_values), 2) if output_values else None
    rows = [
        _row("输入偏差均值", input_pct, "%", "measured" if input_pct is not None else "unmeasured"),
        _row("输出偏差均值", output_pct, "%", "measured" if output_pct is not None else "unmeasured"),
    ]
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        name = str(turn.get("range") or "")
        for kind, key in (("输入", "input_comparison"), ("输出", "output_comparison")):
            comparison = turn.get(key) if isinstance(turn.get(key), dict) else {}
            rows.append(_row(f"{name}档{kind}偏差", comparison.get("delta_percent"), "%",
                             "measured" if _numeric(comparison.get("delta_percent")) else "unmeasured"))
    if input_pct is None and output_pct is None:
        detail = "上游 usage 缺失或无法对齐，本地分词估算不足以形成偏差结论。"
    else:
        detail = f"三档对话输入偏差均值 {input_pct if input_pct is not None else '未测'}%，输出偏差均值 {output_pct if output_pct is not None else '未测'}%。本地分词为估算基线。"
    return {
        "title": "Token 用量偏差", "value": input_pct, "unit": "%",
        "label": "输入偏差均值", "detail": detail,
        "status": status, "estimated": True, "rows": rows,
    }


def _token_audit_display(metrics: dict[str, Any], status: str) -> dict[str, Any]:
    prompt = metrics.get("prompt_tokens")
    prompt = prompt if isinstance(prompt, dict) else {}
    completion = metrics.get("completion_tokens")
    completion = completion if isinstance(completion, dict) else {}

    input_pct = prompt.get("inflation_percent")
    input_count = prompt.get("usable_samples")
    if not _numeric(input_pct):
        ratio = prompt.get("aggregate_ratio")
        if not _numeric(ratio):
            ratio = prompt.get("avg_ratio")
        if _numeric(ratio):
            input_pct = round((ratio - 1) * 100, 2)
        else:
            samples = prompt.get("samples")
            samples = samples if isinstance(samples, list) else []
            valid = [row for row in samples if isinstance(row, dict)
                     and _numeric(row.get("local_tokens")) and row["local_tokens"] > 0
                     and _numeric(row.get("reported_prompt_tokens"))]
            local_sum = sum(row["local_tokens"] for row in valid)
            if local_sum:
                reported_sum = sum(row["reported_prompt_tokens"] for row in valid)
                input_pct = round((reported_sum / local_sum - 1) * 100, 2)
                input_count = len(valid)
    if not _numeric(input_pct):
        input_pct = None
    output_pct = completion.get("inflation_percent")
    if not _numeric(output_pct):
        ratio = completion.get("ratio")
        output_pct = round((ratio - 1) * 100, 2) if _numeric(ratio) else None
    input_measured = _numeric(input_pct)
    output_measured = _numeric(output_pct)
    estimated = bool(prompt.get("estimated") or completion.get("estimated"))
    if not estimated:
        sample_rows = prompt.get("samples")
        estimated = any(isinstance(row, dict) and row.get("local_method") == "estimate"
                        for row in (sample_rows if isinstance(sample_rows, list) else []))
        estimated = estimated or completion.get("local_method") == "estimate"
    local_total = prompt.get("local_total")
    reported_total = prompt.get("reported_total")
    if input_measured:
        count_detail = (f"输入 {reported_total}/{local_total} tokens，{input_count or '若干'} 个有效样本。"
                       if _numeric(local_total) and _numeric(reported_total)
                       else f"输入膨胀 {input_pct:.2f}%。")
    else:
        count_detail = "输入 usage 或可用本地计数不足，未测输入膨胀。"
    if output_measured:
        count_detail += f" 输出同段文本膨胀 {output_pct:.2f}%。"
    else:
        count_detail += " 输出 usage 或可计量文本不足，未测输出膨胀。"
    if estimated:
        count_detail += "本地分词为估算，结果仅供参考。"
    return {
        "title": "输入 token 膨胀", "value": input_pct, "unit": "%",
        "label": "输入膨胀", "detail": count_detail,
        "status": status, "estimated": estimated,
        "rows": [
            _row("输入膨胀", input_pct, "%", "measured" if input_measured else "unmeasured"),
            _row("输入有效样本", input_count, "项",
                 "measured" if input_count is not None else "unmeasured"),
            _row("输出膨胀", output_pct, "%", "measured" if output_measured else "unmeasured"),
        ],
    }


def _billing_display(metrics: dict[str, Any], status: str,
                     summary: str) -> dict[str, Any]:
    """Hidden-billing card: reconstructed cost vs what the panel actually charged."""
    reconciliation = metrics.get("reconciliation")
    reconciliation = reconciliation if isinstance(reconciliation, dict) else {}
    expected = reconciliation.get("expected_quota")
    charged = reconciliation.get("charged_quota_matched")
    matched = reconciliation.get("matched_log_count")
    signals = metrics.get("signals") if isinstance(metrics.get("signals"), dict) else {}
    ours = metrics.get("our_requests") if isinstance(metrics.get("our_requests"), dict) else {}
    logs = metrics.get("panel_logs") if isinstance(metrics.get("panel_logs"), dict) else {}

    ratio = None
    if _numeric(expected) and _numeric(charged) and expected:
        ratio = round((charged / expected - 1) * 100, 2)
    value = ratio if ratio is not None else None
    if _numeric(matched) and matched and _numeric(expected) and _numeric(charged):
        detail = (f"面板日志匹配 {int(matched)} 条：应计 {expected:.1f}，实际扣费 {charged:.1f}。")
    else:
        detail = summary or "没有可对账的面板日志或价格表。"
    bad = sorted(key for key, verdict in signals.items() if verdict == "bad")
    if bad:
        detail += " 未通过信号：" + "、".join(bad) + "。"
    declared = metrics.get("declared_multiplier")
    declared = declared if isinstance(declared, dict) else {}
    multiplier = declared.get("effective_multiplier")
    if value is None:
        # No deviation number to show: say what is missing instead of "未测".
        if not _numeric(logs.get("total")) or not logs.get("total"):
            label = "无面板日志，无法对账"
        elif not _numeric(expected):
            label = "缺少价格表，无法对账"
        else:
            label = "对账数据不足"
    else:
        label = "实际扣费 vs 应计"
    return {
        "title": "隐藏计费偏差", "value": value, "unit": "%" if value is not None else "",
        "label": label, "placeholder": label if value is None else "",
        "detail": detail, "status": status,
        "estimated": False,
        "rows": [
            _row("我方成功请求", ours.get("total"), "次"),
            _row("面板日志条数", logs.get("total"), "条"),
            _row("匹配到的账单条数", matched, "条"),
            _row("应计额度", expected, "quota",
                 "measured" if _numeric(expected) else "unmeasured"),
            _row("实际扣费额度", charged, "quota",
                 "measured" if _numeric(charged) else "unmeasured"),
            _row("面板声明有效倍率", multiplier, "×",
                 "measured" if _numeric(multiplier) else "unmeasured"),
        ],
    }


def _result_display(raw: dict[str, Any], status: str, summary: str) -> dict[str, Any]:
    metrics = _parse_json(raw.get("metrics"))
    metrics = metrics if isinstance(metrics, dict) else {}
    check_id = str(raw.get("check_id") or "")
    if check_id == "fingerprint":
        return _fingerprint_display(metrics, status)
    if check_id == "injection":
        return _injection_display(metrics, status)
    if check_id == "iq":
        return _iq_display(metrics, status)
    if check_id == "token_audit":
        return _token_audit_display(metrics, status)
    if check_id == "token_inflation":
        return _token_inflation_display(metrics, status)
    if check_id == "billing":
        return _billing_display(metrics, status, summary)
    if check_id in {
        "cache", "tools", "web", "knowledge", "thinking",
        "deepseek_official", "kimi_kvv", "vision",
    }:
        return _chanshui_display(check_id, raw, metrics, status, summary)
    title = raw.get("title") if isinstance(raw.get("title"), str) else check_id or "检查结果"
    # For non-core checks retain a direct state instead of exposing raw metrics.
    status_labels = {
        "pass": "检查通过", "warn": "检测到差异", "fail": "检查未通过",
        "error": "未完成", "skipped": "已跳过", "inconclusive": "未测",
    }
    return {"title": _secret(title), "value": None, "unit": "",
            "label": f"状态：{status_labels.get(status, status)}", "detail": summary,
            "status": status, "estimated": False, "rows": []}


def _project_cache_metrics(metrics: Any, status: str) -> tuple[dict[str, Any], str]:
    """Re-evaluate cached verdicts from retained rounds, never stored findings.

    Rate coverage and anomaly evidence are separate: one comparable excess read
    can establish a mismatch even when the six-round rate cannot be calculated.
    Execution errors/skips retain their lifecycle state.
    """
    parsed = _parse_json(metrics)
    current = dict(parsed) if isinstance(parsed, dict) else {}
    accounting = cache_accounting(current)
    rounds = current.get("rounds")
    observed = [row for row in rounds if isinstance(row, dict)
                and row.get("ok") is True and row.get("attempted", True) is not False] \
        if isinstance(rounds, list) else []
    reads = [(token_count(row.get("round")), token_count(row.get("cache_read_tokens")))
             for row in observed]
    writes = [token_count(row.get("round")) for row in observed
              if (token_count(row.get("cache_creation_tokens")) or 0) > 0]
    positive_reads = [turn for turn, value in reads
                      if turn is not None and value is not None and value > 0]
    comparable_turns = {row["round"] for row in accounting["rounds"]
                        if row.get("abnormal_read_tokens") is not None}
    broken_after_write = any(
        turn in comparable_turns and value == 0 and write_turn is not None and turn > write_turn
        for turn, value in reads for write_turn in writes
    )
    excess = [row for row in accounting["rounds"]
              if (row.get("abnormal_read_tokens") or 0) > 0]
    issue = None
    if status in {"error", "skipped"}:
        continuity = "unknown"
    elif excess:
        status = "fail"
        continuity = "inconsistent"
        issue = ("read_on_unseen_prefix" if excess[0]["round"] == 1
                 else "read_exceeds_reusable_prefix")
    elif broken_after_write:
        status = "warn"
        continuity = "partial" if positive_reads else "write_without_read"
    elif not accounting["complete"]:
        status = "inconclusive"
        continuity = "partial" if accounting["valid_rounds"] else "unknown"
    else:
        status = "pass"
        continuity = ("confirmed" if any(turn > 1 for turn in positive_reads)
                      else "within_bounds" if positive_reads else "no_hit_observed")
    current.update({
        "cache_accounting": accounting, "continuity": continuity, "issue": issue,
        "first_read_round": min(positive_reads) if positive_reads else None,
    })
    return current, status


def _chanshui_display(check_id: str, raw: dict[str, Any],
                      metrics: dict[str, Any], status: str,
                      summary: str) -> dict[str, Any]:
    titles = {
        "cache": "缓存注入检测", "tools": "结构化工具调用",
        "web": "联网检索与来源证据", "knowledge": "知识时点估计",
        "thinking": "思考与签名续接", "deepseek_official": "DeepSeek 兼容性（启发式）",
        "kimi_kvv": "Kimi KVV 兼容性（启发式）", "vision": "图表视觉理解",
    }
    title = titles.get(check_id, check_id)
    rows: list[dict[str, Any]] = []
    value: Any = None
    unit = ""
    label = "状态"
    detail = summary
    placeholder = ""
    if check_id == "cache":
        accounting = cache_accounting(metrics)
        rate = accounting["injection_percent"]
        value = ("<0.01" if rate is not None and 0 < rate < 0.01
                 else round(rate, 2) if rate is not None else None)
        unit = "%"
        label = "缓存注入率"
        valid = accounting["valid_rounds"]
        expected = accounting["expected_rounds"]
        if value is None:
            excess = accounting["abnormal_read_tokens"] or 0
            if excess > 0:
                placeholder = "整体注入率未知"
                detail = (
                    f"已核验轮次发现 {excess} 个超额缓存读取 token；有效 {valid}/{expected} 轮。"
                    "整体缓存注入率未知：其余轮次缺少完整输入、缓存读取或可复用前缀基线。"
                    "这是上报计量异常，不证明实际扣费或服务端缓存造假。"
                )
            elif status == "warn":
                placeholder = "整体注入率未知"
                detail = (
                    "已报告写入后，至少一个后续轮次明确读取为零，缓存连续性存在差异。"
                    f"有效 {valid}/{expected} 轮；整体缓存注入率未知，不把缺测计为 0%。"
                )
            else:
                placeholder = ("缓存字段缺失" if not accounting["reported_read_rounds"]
                               else "数据不足，无法计算注入率")
                detail = (f"有效 {valid}/{expected} 轮；未形成可核验的超额读取证据。"
                          "缺少完整输入、缓存读取或可复用前缀基线，"
                          "不把缺测、失败或重试后命中记为 0%，也不据此判定无异常。")
        else:
            percent_text = value if isinstance(value, str) else f"{value:g}"
            detail = (
                f"异常缓存读取 {accounting['abnormal_read_tokens']}/"
                f"{accounting['comparable_input_tokens']} 个完整输入 token，"
                f"缓存注入率 {percent_text}%；有效 {valid}/{expected} 轮。"
                "正常写入和后续复用不计为注入；0% 表示本次未观察到超额读取，"
                "不是缓存命中率，也不证明实际扣费。"
            )
            if status == "warn":
                detail += "但已报告写入后的部分轮次明确读取为零，缓存连续性存在差异。"
        read_total = accounting["reported_read_tokens"]
        write_total = accounting["reported_write_tokens"]
        first_read = metrics.get("first_read_round")
        rows = [
            _row("缓存注入率", value, "%", "measured" if value is not None else "unmeasured"),
            _row("异常缓存读取", accounting["abnormal_read_tokens"], "token"),
            _row("有效轮次完整输入", accounting["comparable_input_tokens"], "token"),
            _row("有效轮次", f"{valid}/{expected}", "轮"),
            _row("命中轮次", accounting["hit_rounds"], "轮"),
            _row("首次读到缓存", f"第 {first_read} 轮" if _numeric(first_read)
                 else ("未命中" if read_total is not None else "上游未提供"), ""),
            _row("累计读取 tokens", read_total, "token"),
            _row("累计写入 tokens", write_total if write_total is not None else "上游未提供",
                 "token" if write_total is not None else ""),
        ]
    elif check_id == "tools":
        value = metrics.get("tool_verdict")
        label = "工具调用结论"
        rows = [
            _row("结构化调用数", metrics.get("tool_call_count"), "次"),
            _row("参数校验", "通过" if metrics.get("arguments_valid") else "未通过"
                 if metrics.get("arguments_valid") is False else "未知"),
            _row("确认 token 匹配", "是" if metrics.get("confirmation_exact") else "否"
                 if metrics.get("confirmation_exact") is False else "未测"),
            _row("后续工具调用", metrics.get("second_tool_call_count"), "次"),
        ]
    elif check_id == "web":
        value = metrics.get("release_version")
        label = "检索版本"
        rows = [
            _row("搜索已执行", metrics.get("web_search_completed")),
            _row("来源 URL", len(metrics.get("search_urls") or []), "个"),
        ]
    elif check_id == "knowledge":
        value = metrics.get("estimated_cutoff")
        unit = "日期"
        label = "估计知识时点"
        rows = [
            _row("估计边界下限", metrics.get("lower_bound"), "日期"),
            _row("估计边界上限", metrics.get("upper_bound"), "日期"),
            _row("已知事件", len(metrics.get("events_known") or []), "项"),
            _row("未回忆事件", len(metrics.get("events_not_recalled") or []), "项"),
        ]
    elif check_id == "thinking":
        raw_score = raw.get("score")
        value = raw_score if _numeric(raw_score) else None
        unit = "/100" if value is not None else ""
        label = "思考兼容度"
        rows = [
            _row("原始题目得分", metrics.get("score"),
                 f"/{metrics.get('max_score')}" if _numeric(metrics.get("max_score")) else "分"),
            _row("签名存在", metrics.get("signature_length", 0) > 0),
            _row("原签名续接", (metrics.get("strictness") or {}).get(
                "original_signature_continuation", "unknown")),
            _row("修改签名拒绝", (metrics.get("strictness") or {}).get(
                "modified_signature_rejection", "unknown")),
        ]
    elif check_id in {"deepseek_official", "kimi_kvv"}:
        value = metrics.get("verdict")
        label = "启发式结论"
        checks = metrics.get("checks") if isinstance(metrics.get("checks"), dict) else {}
        known = sum(isinstance(item, dict) and item.get("verdict") not in {None, "unknown"}
                    for item in checks.values())
        rows = [
            _row("已观察探针", known, "项"),
            _row("探针总数", len(checks), "项"),
            _row("身份性质", "行为启发式；不证明官方来源"),
        ]
    elif check_id == "vision":
        raw_score = raw.get("score")
        value = raw_score if _numeric(raw_score) else metrics.get("score")
        unit = "/100" if _numeric(value) else ""
        label = "视觉任务得分"
        rows = [
            _row("识别部分", metrics.get("recognized_score"),
                 f"/{metrics.get('recognized_max')}" if _numeric(metrics.get("recognized_max")) else "分"),
            _row("答案部分", metrics.get("answer_score"),
                 f"/{metrics.get('answer_max')}" if _numeric(metrics.get("answer_max")) else "分"),
            _row("预期答案", metrics.get("expected_answer")),
            _row("模型答案", metrics.get("answer")),
        ]
    return {
        "title": title, "value": value, "unit": unit, "label": label,
        "placeholder": placeholder,
        "detail": _secret(str(detail or "")), "status": status,
        "estimated": check_id in {"knowledge", "token_inflation"}, "rows": rows,
    }


def _direct_warning_copy(value: Any) -> str:
    text = str(value or "")
    for old, new in (
        ("检查发现需要关注的情况", "检测到差异"),
        ("检测已完成，存在需要关注的项目", "检测已完成，存在差异"),
        ("需要关注", "检测到差异"),
        ("需复核", "检测结果已列出"),
        ("待复核", "单项结果"),
        ("建议复核", "建议查看具体数据"),
        ("复核线索", "身份自述线索"),
    ):
        text = text.replace(old, new)
    return text


def _direct_warning_detail(raw: dict[str, Any], display: dict[str, Any], summary: str) -> str:
    detail = _direct_warning_copy(display.get("detail") or summary or "检测到差异。")
    findings = raw.get("findings")
    if not isinstance(findings, list):
        findings = []
    titles = [_direct_warning_copy(item.get("title")) for item in findings
              if isinstance(item, dict) and str(item.get("title") or "").strip()]
    additions = [title for title in titles if title and title not in detail][:3]
    if additions:
        detail = f"{detail} 检测结果：{'；'.join(additions)}。"
    return detail


def public_result(result: Any) -> dict[str, Any]:
    """Project one current or historical check result without score fields."""
    raw = _model_dict(result)
    if not isinstance(raw, dict):
        return {"conclusion": "检查结果不可用。", "summary": "检查结果不可用。"}
    status = _status_text(raw.get("status"))
    stored_status = status
    if raw.get("check_id") == "cache":
        metrics, status = _project_cache_metrics(raw.get("metrics"), status)
        raw = {**raw, "metrics": metrics, "status": status}
    clean = public_report(raw)
    if status != stored_status:
        clean["stored_status"] = stored_status
    summary = raw.get("summary") or raw.get("conclusion") or ""
    if not isinstance(summary, str) or not summary.strip() or _SCORE_TEXT.search(summary):
        summary = _status_conclusion(status)
    summary = _secret(summary)
    display = _result_display(raw, status, summary)
    if raw.get("check_id") == "cache":
        # Recomputed metrics, verdict and wording agree without rewriting the
        # historical result or treating missing rounds as zero injection.
        summary = display["detail"]
    if status == CheckStatus.WARN.value:
        summary = (_direct_warning_copy(display["detail"]) if raw.get("check_id") == "cache"
                   else _direct_warning_detail(raw, display, summary))
        display["detail"] = summary
        findings = clean.get("findings")
        if isinstance(findings, list):
            for finding in findings:
                if not isinstance(finding, dict):
                    continue
                for key in ("title", "detail"):
                    if isinstance(finding.get(key), str):
                        finding[key] = _direct_warning_copy(finding[key])
    clean["status"] = status
    clean["summary"] = summary
    clean["conclusion"] = summary
    clean["display"] = public_report(display)
    if raw.get("check_id") == "cache" and isinstance(clean.get("findings"), list):
        clean["findings"] = [public_finding(finding, clean) for finding in clean["findings"]]
    return clean


def public_finding(finding: Any, cache_result: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep historical evidence, but label cache findings with the current verdict."""
    raw = _model_dict(finding)
    if not isinstance(raw, dict):
        return {}
    clean = public_report(raw)
    if raw.get("check_id") != "cache" or not cache_result:
        return clean
    metrics = cache_result.get("metrics") or {}
    accounting = metrics.get("cache_accounting") or {}
    status = cache_result.get("status", "inconclusive")
    detail = cache_result.get("summary") or "缓存计量证据不足。"
    if (accounting.get("abnormal_read_tokens") or 0) > 0:
        updates = {"severity": "high", "title": "缓存读取计量超出可复用前缀上界", "detail": detail}
    elif status == "warn":
        updates = {"severity": "medium", "title": "缓存写入后的读取连续性不稳定", "detail": detail}
    else:
        updates = {
            "severity": "info", "title": "历史缓存判定已更正",
            "detail": f"按当前规则重算，原发现不再构成已证实的缓存异常。{detail}原始证据仍保留。",
        }
    for key, value in updates.items():
        if clean.get(key) != value:
            clean.setdefault(f"stored_{key}", clean.get(key))
            clean[key] = value
    clean["current_assessment"] = public_report({
        "status": status, "summary": detail, "cache_accounting": accounting,
    })
    return clean


def _parse_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _suite_ids(run: dict[str, Any]) -> list[str]:
    suite = _parse_json(run.get("suite"))
    if not isinstance(suite, list):
        return []
    return [str(value) for value in suite if str(value) != "panel_sync"]


def _billing_cancellation(result: Any) -> dict[str, str] | None:
    """Recognize absent billing sources, including pre-cancellation history."""
    raw = _model_dict(result)
    if not isinstance(raw, dict) or raw.get("check_id") != "billing":
        return None
    status = _status_text(raw.get("status"))
    metrics = _parse_json(raw.get("metrics"))
    metrics = metrics if isinstance(metrics, dict) else {}
    error = raw.get("error") or metrics.get("_error")
    if status in {"error", "fail"} or error not in (None, "", "not_applicable"):
        return None
    logs = metrics.get("panel_logs")
    logs = logs if isinstance(logs, dict) else {}
    reconciliation = metrics.get("reconciliation")
    reconciliation = reconciliation if isinstance(reconciliation, dict) else {}
    # Do not hide actual bills/findings, even when stale metadata claims the
    # source was absent. Missing counters alone are not evidence of no source.
    if (raw.get("findings") or logs.get("sample") or metrics.get("log_self_consistency")
            or any(_numeric(logs.get(key)) and logs[key] > 0
                   for key in ("total", "usage", "error"))
            or any(_numeric(reconciliation.get(key)) and reconciliation[key] > 0
                   for key in ("matched_log_count", "charged_quota_matched"))):
        return None
    summary = str(raw.get("summary") or "")
    explicit = status == "skipped" and (
        error == "not_applicable" or metrics.get("cancelled") is True)
    manual = status == "skipped" and "未关联面板实例" in summary and "跳过账单对账" in summary
    no_logs = (status in {"pass", "warn", "inconclusive", "skipped"}
               and _numeric(logs.get("total")) and logs["total"] == 0)
    if not (explicit or manual or no_logs):
        return None
    reason = (summary if explicit else
              "已取消账单对账：未关联可用的面板日志数据源，无法对账。" if manual else
              "已取消账单对账：无面板日志，无法对账。")
    return {"check_id": "billing", "title": str(raw.get("title") or "隐藏计费"),
            "reason": reason}


def public_run(run: Any, results: Any = None) -> dict[str, Any]:
    """Project a run row and its summary, including legacy stored summaries."""
    raw_run = _model_dict(run)
    if not isinstance(raw_run, dict):
        raw_run = {}
    raw_summary = _parse_json(raw_run.get("summary"))
    if not isinstance(raw_summary, dict):
        # RunSummary model instances keep their fields at the top level.
        raw_summary = raw_run

    raw_results = results
    if raw_results is None:
        raw_results = raw_summary.get("checks") or raw_run.get("results") or []
    if not isinstance(raw_results, (list, tuple)):
        raw_results = []
    cancelled = raw_summary.get("cancelled_checks")
    cancelled_by_id = {str(item.get("check_id")): dict(item) for item in cancelled
                       if isinstance(item, dict) and item.get("check_id")} \
        if isinstance(cancelled, list) else {}
    for result in raw_results:
        item = _model_dict(result)
        cancellation = _billing_cancellation(item)
        if cancellation:
            cancelled_by_id["billing"] = cancellation
        elif isinstance(item, dict) and item.get("check_id") == "billing":
            # An actual result wins over stale cancellation metadata.
            cancelled_by_id.pop("billing", None)
    cancelled_checks = list(cancelled_by_id.values())
    cancelled_ids = set(cancelled_by_id)
    checks = []
    for result in raw_results:
        item = _model_dict(result)
        if isinstance(item, dict) and str(item.get("check_id")) in cancelled_ids:
            continue
        checks.append(public_result(result))
    cards = [
        {**item["display"], "check_id": item.get("check_id")}
        for item in checks if isinstance(item.get("display"), dict)
    ]
    cache_reclassified = any(
        item.get("check_id") == "cache" and item.get("stored_status") is not None
        and item["stored_status"] != item.get("status") for item in checks
    )

    suite = _suite_ids(raw_run)
    # Cancelled sources have no verdict and do not count as missing coverage.
    if cancelled_ids:
        suite = [check_id for check_id in suite if check_id not in cancelled_ids]
    suite_known = bool(suite)
    statuses = [str(item.get("status") or "inconclusive") for item in checks]
    completed = sum(status not in {"error", "skipped"} for status in statuses)
    errors = sum(status == "error" for status in statuses)
    skipped = sum(status == "skipped" for status in statuses)
    present = {item.get("check_id") for item in checks}
    missing = max(0, len(set(suite) - present))
    coverage = {
        "known": suite_known,
        "requested": len(suite) if suite_known else None,
        "completed": completed,
        "errors": errors,
        "skipped": skipped,
        "missing": missing if suite_known else None,
    }

    run_status = str(_enum_value(raw_run.get("status") or raw_summary.get("status") or "done"))
    stored_status = run_status
    run_error = raw_run.get("error") or raw_summary.get("error")
    if (cancelled_checks and run_status == RunStatus.PARTIAL.value
            and suite_known and not (errors or skipped or missing or run_error)):
        # Old manual targets were marked partial solely for skipped billing.
        # Correct only the projection, not the persisted historical record.
        run_status = RunStatus.DONE.value
    canceled = run_status in {RunStatus.CANCELED.value, "cancelled"}
    incomplete = canceled or run_status in {RunStatus.FAILED.value, "error"} \
        or not suite or bool(errors or missing) \
        or bool(skipped and run_status != RunStatus.PARTIAL.value)
    raw_overall = str(_enum_value(raw_summary.get("overall_status") or "inconclusive"))
    stored_overall = raw_overall
    if (cancelled_checks or cache_reclassified) and not incomplete and not run_error:
        # Only invalidate an old aggregate when a known projection changed its
        # inputs. Other checks' historical verdicts remain authoritative.
        raw_overall = next((value for value in ("fail", "warn", "inconclusive")
                            if value in statuses), "pass")
    if incomplete:
        overall = CheckStatus.ERROR.value
        if canceled:
            conclusion = f"运行已取消，结果不完整（已完成 {completed} 项）。"
        elif not suite_known:
            conclusion = f"检测范围未知：缺少原始套件信息，仅保留 {completed} 项结果，不能确认完整覆盖。"
        else:
            conclusion = f"运行未完成（已完成 {completed}/{len(suite)} 项，错误 {errors} 项，跳过 {skipped} 项）。"
    else:
        overall = raw_overall
        if "fail" in statuses:
            overall = "fail"
        elif "warn" in statuses and overall != "fail":
            overall = "warn"
        elif run_status == RunStatus.PARTIAL.value and overall == "pass":
            overall = "warn"
        elif "inconclusive" in statuses and overall == "pass":
            overall = "inconclusive"
        if overall == "warn":
            conclusion = ("部分检查因目标模型不适用而跳过；已完成项目的差异与数值见下方结果。"
                          if run_status == RunStatus.PARTIAL.value else
                          "检测已完成；各项数值、差异与缺项见下方结果。")
        else:
            conclusion = (raw_summary.get("conclusion")
                          if overall == raw_overall and not cancelled_checks
                          and not cache_reclassified else "")
            if not isinstance(conclusion, str) or not conclusion or _SCORE_TEXT.search(conclusion):
                conclusion = {
                    "pass": "检测已完成，未发现已验证的未通过项。",
                    "fail": "检测已完成，发现未通过项。",
                    "error": "运行未完成。",
                    "skipped": "运行未完成，存在跳过项。",
                    "inconclusive": "检测已完成，但结果不足以形成明确结论。",
                }.get(overall, "结果不足以形成明确结论。")
        conclusion = _secret(conclusion)

    if cancelled_checks:
        # Cancelled items are excluded from coverage, but the page must still
        # say which checks were dropped and why.
        detail = "；".join(
            f"{_secret(str(item.get('title') or item.get('check_id') or ''))}"
            f"：{_secret(str(item.get('reason') or ''))}"
            for item in cancelled_checks)
        conclusion += f"（已取消不适用的检测项 — {detail}）"

    report_summary = {
        "run_id": raw_summary.get("run_id", raw_run.get("id", raw_run.get("run_id"))),
        "target_id": raw_summary.get("target_id", raw_run.get("target_id")),
        "status": run_status,
        "overall_status": overall,
        "conclusion": conclusion,
        "coverage": coverage,
        "checks": checks,
        "cards": cards,
        "requests_used": raw_summary.get("requests_used", raw_run.get("requests_used", 0)) or 0,
        "tokens_used": raw_summary.get("tokens_used", raw_run.get("tokens_used", 0)) or 0,
        "error": raw_summary.get("error", raw_run.get("error")),
        # Keep the watchdog record (aborts, recovery canaries, proxy bypass) in
        # the exported report: it explains a blip that the run survived.
        "upstream_health": raw_summary.get("upstream_health") or {},
        "cancelled_checks": cancelled_checks,
    }
    if cache_reclassified and overall != stored_overall:
        report_summary["stored_overall_status"] = stored_overall
    clean_run = public_report({key: value for key, value in raw_run.items()
                               if key not in {"summary", "results"}})
    if run_status != stored_status:
        clean_run["stored_status"] = stored_status
        clean_run["status"] = run_status
    clean_run["summary"] = public_report(report_summary)
    return clean_run


__all__ = ["public_report", "public_result", "public_finding", "public_run"]
