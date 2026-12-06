"""Billing reconciliation check — compares our own measured usage against
the panel's logs and pricing tables (new-api / sub2api adapters).

This is where "凭空产生高额扣费" (phantom high charges) is proven: we know
exactly how many requests we sent and how many tokens they contained, so
we can rebuild the expected cost from the panel's own ratio tables and
compare against what was actually charged in its logs.

Runs only when the run was launched against a discovered panel instance
with an adapter attached and credentials available.
"""
from __future__ import annotations

import time
from typing import Any

from ..models import CheckStatus, Severity
from .base import Check, CheckContext, register


@register
class BillingCheck(Check):
    check_id = "billing"
    title = "隐藏计费与幽灵扣费检测"
    category = "billing"
    description = "用面板自身的价格表重建本次探针的应计费用，与实际账单/日志比对，检测虚高扣费与幽灵请求"

    default_suite = True

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        adapter = ctx.extra.get("adapter")
        if adapter is None or not ctx.instance:
            return self.result(
                CheckStatus.SKIPPED, None, 0.0,
                "已取消账单对账：未关联可用的面板日志数据源，无法对账。",
                {"cancelled": True, "reason": "no_panel_source"},
                [], started, ctx, error="not_applicable")

        # Upstream-direct targets are probed straight at the upstream with the
        # account's own key: the panel neither serves nor logs these requests,
        # so there is no bill to reconcile (and comparing our requests with the
        # panel's unrelated traffic would produce a false "ghost request"
        # finding). Cancel with the reason instead of showing a permanent
        # unmeasured "未测" item.
        if bool((ctx.spec.extra or {}).get("upstream_direct")):
            ok_count = 0
            if ctx.store is not None and ctx.run_id:
                try:
                    ok_count = sum(1 for row in ctx.store.list_probe_records(ctx.run_id)
                                   if row.get("ok"))
                except Exception:
                    ok_count = 0
            where = str(ctx.spec.base_url or "").strip()
            where = f"（{where}）" if where else ""
            limitation = (f"该目标为「上游直连」账号{where}：探针直接请求上游，不经由面板，"
                          f"面板日志不会记录这 {ok_count} 个请求，没有可对账的数据。")
            return self.result(
                CheckStatus.SKIPPED, None, 0.0,
                "已取消账单对账：该目标为「上游直连」账号，探针不经由面板，"
                "面板日志没有这些请求，无法对账。",
                {"cancelled": True, "reason": "upstream_direct",
                 "our_requests": {"ok": ok_count},
                 "reconciliation_limitation": limitation},
                [], started, ctx, error="not_applicable")

        findings = []
        metrics: dict[str, Any] = {}
        signals: dict[str, str] = {}

        # ---------- 1. our own request ledger ---------------------------
        records = []
        if ctx.store is not None and ctx.run_id:
            records = ctx.store.list_probe_records(ctx.run_id)
        sent_ok = [r for r in records if r.get("ok")]
        metrics["our_requests"] = {
            "total": len(records), "ok": len(sent_ok),
            "prompt_tokens_reported": sum(int(r.get("reported_prompt") or 0) for r in sent_ok),
            "completion_tokens_reported": sum(int(r.get("reported_completion") or 0) for r in sent_ok),
        }

        # ---------- 2. panel logs ---------------------------------------
        since = started - 1800  # 30 min window before run start
        try:
            logs = await adapter.recent_logs(since_ts=since, limit=500)
        except Exception as exc:
            return self.result(
                CheckStatus.INCONCLUSIVE, None, 0.3,
                f"无法读取面板日志：{type(exc).__name__}: {exc}",
                metrics, findings, started, ctx)

        usage_logs = [l for l in logs if not l.get("is_error")]
        error_logs = [l for l in logs if l.get("is_error")]
        metrics["panel_logs"] = {
            "total": len(logs), "usage": len(usage_logs), "error": len(error_logs),
            "sample": logs[:10],
        }

        # ---------- 3. phantom requests ---------------------------------
        # Logs in the window that we cannot attribute to our own probe ledger.
        known_token_names = {r.get("purpose") for r in records}
        if not logs:
            # No panel rows at all in the window: there is nothing to reconcile
            # against, so "no phantom charge" would be an unearned pass. This is
            # an absent data source rather than a finding: cancel the check
            # (the runner drops it from the run) instead of reporting an
            # unmeasured "未测" item.
            signals["ghost_requests"] = "unknown"
            metrics["reconciliation_limitation"] = (
                f"窗口内面板日志为 0 条，无法与本次发出的 {len(sent_ok)} 个请求对账"
                "（面板日志未开启、延迟写入，或目标关联的实例与实际渠道不一致）。")
            metrics["cancelled"] = True
            metrics["signals"] = signals
            return self.result(
                CheckStatus.SKIPPED, None, 0.0,
                "已取消账单对账：面板窗口内日志为 0 条，没有可对账的数据。",
                metrics, findings, started, ctx, error="not_applicable")
        elif len(logs) > len(records) * 1.5 + 5 and records:
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "billing",
                "面板日志条目远多于本工具发出的请求（疑似幽灵请求）",
                detail=(f"本次探针向该渠道发出 {len(records)} 个请求，但面板窗口内有 "
                        f"{len(logs)} 条日志。若其他程序未在同时使用该渠道，"
                        "说明存在无法解释的额外调用/计费。"),
                evidence={"our": len(records), "panel": len(logs),
                          "panel_sample": logs[:5]},
                weight=0.9,
            ))
            signals["ghost_requests"] = "warn"
        else:
            signals["ghost_requests"] = "good"

        # ---------- 4. cost reconstruction ------------------------------
        pricing = None
        try:
            pricing = await adapter.pricing_snapshot()
            metrics["pricing"] = pricing
        except Exception as exc:
            metrics["pricing"] = {"error": f"{type(exc).__name__}: {exc}"}

        if pricing and pricing.get("model_ratios"):
            expected_total = 0.0
            charged_total = 0.0
            rows = []
            for rec in sent_ok:
                model = rec.get("model") or ""
                prompt = int(rec.get("reported_prompt") or 0)
                completion = int(rec.get("reported_completion") or 0)
                cached = int(rec.get("reported_cached") or 0) + int(rec.get("reported_cache_read") or 0)
                expected = _expected_quota(pricing, model, prompt, completion, cached)
                rows.append({"model": model, "prompt": prompt, "completion": completion,
                             "cached": cached, "expected_quota": expected})
                if expected is not None:
                    expected_total += expected
            matched_charged, matched_count = _match_logs(usage_logs, records)
            charged_total = matched_charged
            metrics["reconciliation"] = {
                "expected_quota": round(expected_total, 3),
                "charged_quota_matched": round(charged_total, 3),
                "matched_log_count": matched_count,
                "rows_sample": rows[:20],
            }
            if expected_total > 0 and matched_count > 0:
                ratio = charged_total / expected_total
                tol = float(ctx.cfg.get("billing", "cost_delta_tolerance", default=0.15))
                if ratio > 1 + tol:
                    signals["cost_inflation"] = "bad"
                    findings.append(self.finding(
                        self.check_id, Severity.CRITICAL, "billing",
                        f"实际扣费高于应计费用 {ratio - 1:.0%}",
                        detail=(f"按面板自身倍率表重建的应计额度为 {expected_total:.1f}，"
                                f"日志中匹配到的实际扣费为 {charged_total:.1f}（比值 {ratio:.2f}）。"
                                "可能的原因：隐形倍率加成、token 虚增叠加、或缓存字段重复计费。"),
                        evidence=metrics["reconciliation"], weight=1.6,
                    ))
                elif ratio < 1 - tol:
                    signals["cost_inflation"] = "warn"
                    findings.append(self.finding(
                        self.check_id, Severity.LOW, "billing",
                        "实际扣费低于应计费用（可能少计费）",
                        detail=f"比值 {ratio:.2f}，请核对倍率表是否与预期一致。",
                        evidence=metrics["reconciliation"], weight=0.4,
                    ))
                else:
                    signals["cost_inflation"] = "good"
            else:
                signals["cost_inflation"] = "unknown"
        else:
            signals["cost_inflation"] = "unknown"

        # ---------- 4b. per-log self-consistency -------------------------
        # new-api stores the ratios it used inside logs.other; rebuilding the
        # charge from those ratios catches "凭空扣费" even without our own
        # requests, and works per log entry.
        self_checks: list[dict[str, Any]] = []
        for log in usage_logs:
            verdict = _verify_log_self_consistency(log)
            if verdict is not None:
                self_checks.append(verdict)
        metrics["log_self_consistency"] = self_checks[:50]
        if self_checks:
            inflated = [c for c in self_checks if c["ratio"] > 1 + 0.15]
            deflated = [c for c in self_checks if c["ratio"] < 1 - 0.15]
            if inflated:
                worst = max(inflated, key=lambda c: c["ratio"])
                signals["log_self_consistency"] = "bad"
                findings.append(self.finding(
                    self.check_id, Severity.CRITICAL, "billing",
                    f"日志自证扣费高于其自身倍率计算值（{len(inflated)}/{len(self_checks)} 条）",
                    detail=(f"按日志记录的模型倍率/补全倍率/缓存倍率重建，"
                            f"应计 {worst['expected']:.1f} quota，实际扣除 "
                            f"{worst['charged']:.1f}（比值 {worst['ratio']:.2f}）。"
                            "倍率一致却多扣，说明扣费与配置不符。"),
                    evidence={"worst": worst, "samples": self_checks[:10]},
                    weight=1.6,
                ))
            elif deflated:
                signals["log_self_consistency"] = "warn"
            else:
                signals["log_self_consistency"] = "good"

        # ---------- 5. billed errors ------------------------------------
        billed_errors = [l for l in error_logs if (l.get("quota") or 0) > 0]
        if billed_errors:
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "billing",
                f"{len(billed_errors)} 条失败请求仍被计费",
                detail="错误日志（如 4xx/5xx、内容过滤、超时）仍扣除了额度。",
                evidence={"billed_errors": billed_errors[:5]}, weight=1.3,
            ))
            signals["billed_errors"] = "bad"
        else:
            signals["billed_errors"] = "good" if error_logs else "unknown"

        # ---------- 4c. declared vs billed multiplier -------------------
        # sub2api exposes the multiplier it applies to THIS key
        # (GET /v1/sub2api/billing?include=group) on the data plane, which is
        # not balance-gated.  Comparing it with the multiplier recorded in the
        # panel's own logs catches hidden/peak/group-rate surcharges — a direct
        # "凭空高额扣费" pattern.
        declared = await _declared_multiplier(ctx)
        if declared and declared.get("effective_multiplier") is not None:
            metrics["declared_multiplier"] = declared
            declared_value = float(declared["effective_multiplier"])
            logged_values: list[tuple[float, dict[str, Any]]] = []
            for log in usage_logs:
                ratios = log.get("ratios") or {}
                for key in ("rate_multiplier",):
                    value = ratios.get(key)
                    try:
                        value_f = float(value) if value is not None else None
                    except (TypeError, ValueError):
                        value_f = None
                    if value_f:
                        logged_values.append((value_f, log))
                        break
            if logged_values:
                worst_value, worst_log = max(logged_values, key=lambda kv: kv[0])
                ratio = worst_value / declared_value if declared_value else 1.0
                metrics["multiplier_comparison"] = {
                    "declared": declared_value,
                    "logged_values": [v for v, _ in logged_values][:20],
                    "ratio": round(ratio, 4),
                    "peak_enabled": declared.get("peak_rate_enabled"),
                    "log_sample": {k: worst_log.get(k) for k in
                                   ("model", "quota", "prompt_tokens",
                                    "completion_tokens")},
                }
                if ratio > 1.15:
                    signals["multiplier_consistency"] = "bad"
                    findings.append(self.finding(
                        self.check_id, Severity.CRITICAL, "billing",
                        f"面板日志中的倍率高于向我声明的生效倍率（{ratio:.2f}×）",
                        detail=(f"该 key 的生效倍率（面板自身接口声明）为 {declared_value}，"
                                f"但日志里按 {worst_value} 计费（峰时倍率开关="
                                f"{declared.get('peak_rate_enabled')}）。"
                                "存在未披露的倍率加成。"),
                        evidence=metrics["multiplier_comparison"], weight=1.5,
                    ))
                elif ratio < 0.85:
                    signals["multiplier_consistency"] = "warn"
                else:
                    signals["multiplier_consistency"] = "good"

        # ---------- verdict ---------------------------------------------
        bad = [k for k, v in signals.items() if v == "bad"]
        warn = [k for k, v in signals.items() if v == "warn"]
        good = [k for k, v in signals.items() if v == "good"]
        known = len(bad) + len(warn) + len(good)
        metrics["signals"] = signals
        if known == 0:
            limitation = str(metrics.get("reconciliation_limitation") or "").strip()
            summary = (f"无法完成账单对账：{limitation}" if limitation
                       else "无法完成账单对账（缺少价格表或日志）")
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.3, summary, metrics,
                               findings, started, ctx)
        score = round(100.0 * (len(good) + 0.5 * len(warn)) / known, 2)
        status = CheckStatus.FAIL if bad else (CheckStatus.WARN if warn else CheckStatus.PASS)
        summary = f"计费对账得分 {score}；" + "、".join(f"{k}={v}" for k, v in signals.items())
        return self.result(status, score, min(0.9, 0.35 + 0.12 * known),
                           summary, metrics, findings, started, ctx)


# --------------------------------------------------------------------------
async def _declared_multiplier(ctx: CheckContext) -> dict[str, Any] | None:
    """Ask the panel (data plane, key-scoped) which multiplier it applies to us.

    sub2api: GET {base}/v1/sub2api/billing?include=group.  The endpoint is not
    balance-gated, so it works even for a zero-balance key (verified live).
    """
    import httpx

    base = (ctx.spec.base_url or "").rstrip("/")
    if not base or not ctx.spec.api_key:
        return None
    url = base + "/v1/sub2api/billing?include=group"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, headers={
                "Authorization": f"Bearer {ctx.spec.api_key}"})
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except Exception:
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None
    out: dict[str, Any] = {"raw": {k: data[k] for k in list(data)[:15]}}
    for key in ("effective_rate_multiplier", "resolved_rate_multiplier",
                "rate_multiplier", "multiplier"):
        if data.get(key) is not None:
            out["effective_multiplier"] = data[key]
            break
    for key in ("group_name", "group_rate_multiplier", "peak_rate_enabled",
                "billing_scope", "schema_version"):
        if data.get(key) is not None:
            out[key] = data[key]
    return out


def _expected_quota(pricing: dict[str, Any], model: str, prompt: int,
                    completion: int, cached: int,
                    cache_creation: int = 0, group_ratio: float = 1.0) -> float | None:
    """Rebuild cost from the panel's own ratio tables (new-api conventions).

    new-api formula:  quota = (net_prompt + cached*cache_ratio
                      + cache_write*create_cache_ratio + completion*completion_ratio)
                      * model_ratio * group_ratio
    """
    ratios = pricing.get("model_ratios") or {}
    completion_ratios = pricing.get("completion_ratios") or {}
    cache_ratios = pricing.get("cache_ratios") or {}
    create_cache_ratios = pricing.get("create_cache_ratios") or {}
    quota_per_unit = float(pricing.get("quota_per_unit") or 500000)
    ratio = ratios.get(model)
    if ratio is None:
        for key, value in ratios.items():
            if key.lower() == model.lower() or key.lower() in model.lower():
                ratio = value
                break
    if ratio is None:
        return None
    comp_ratio = completion_ratios.get(model, 1.0)
    cache_ratio = cache_ratios.get(model, 0.25)
    create_ratio = create_cache_ratios.get(model, 1.25)
    try:
        ratio = float(ratio)
        comp_ratio = float(comp_ratio)
        cache_ratio = float(cache_ratio)
        create_ratio = float(create_ratio)
    except (TypeError, ValueError):
        return None
    uncached = max(0, prompt - cached - cache_creation)
    cost_usd = (
        uncached * ratio
        + cached * ratio * cache_ratio
        + cache_creation * ratio * create_ratio
        + completion * ratio * comp_ratio
    ) / 1_000_000.0 * float(group_ratio or 1.0)
    return cost_usd * quota_per_unit


def _verify_log_self_consistency(log: dict[str, Any]) -> dict[str, Any] | None:
    """Rebuild one log entry's charge from the ratios stored with it."""
    ratios = log.get("ratios")
    if not isinstance(ratios, dict) or not ratios:
        return None
    model_ratio = ratios.get("model_ratio") or ratios.get("model_price")
    if not model_ratio:
        return None
    try:
        model_ratio = float(model_ratio)
        completion_ratio = float(ratios.get("completion_ratio") or 1.0)
        cache_ratio = float(ratios.get("cache_ratio") or 1.0)
        create_ratio = float(ratios.get("cache_creation_ratio")
                             or ratios.get("create_cache_ratio") or 1.25)
        group_ratio = float(ratios.get("group_ratio")
                           or ratios.get("user_group_ratio") or 1.0)
    except (TypeError, ValueError):
        return None
    prompt = int(log.get("prompt_tokens") or 0)
    completion = int(log.get("completion_tokens") or 0)
    cached = int(log.get("cached_tokens") or 0)
    create = int(log.get("cache_creation_tokens") or 0)
    expected = ((max(0, prompt - cached - create)
                 + cached * cache_ratio
                 + create * create_ratio
                 + completion * completion_ratio)
                * model_ratio * group_ratio)
    charged = float(log.get("quota") or 0)
    if expected <= 0:
        return None
    # model_price style logs bill a flat per-request price
    if ratios.get("model_price") and not ratios.get("model_ratio"):
        expected = float(ratios["model_price"]) * group_ratio
    return {
        "model": log.get("model"),
        "expected": round(expected, 4),
        "charged": round(charged, 4),
        "ratio": round(charged / expected, 4),
        "prompt": prompt, "completion": completion,
        "cached": cached, "cache_creation": create,
        "ratios": {k: v for k, v in list(ratios.items())[:10]},
    }


def _match_logs(logs: list[dict[str, Any]], records: list[dict[str, Any]]) -> tuple[float, int]:
    """Sum quota of the most recent logs matching our models."""
    models = {r.get("model") for r in records if r.get("ok")}
    total = 0.0
    count = 0
    for log in logs:
        if log.get("model") in models:
            total += float(log.get("quota") or 0)
            count += 1
    return total, count
