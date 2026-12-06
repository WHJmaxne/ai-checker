"""Unscored estimate of a model's dated-event knowledge boundary.

The check uses a small named timeline and an adaptive binary search. Each
question is a single strict JSON multiple-choice response, sent serially. The
result is an approximate interval, never a capability score or model-tier
judgment.
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest
from .base import Check, CheckContext, register


# Dates are fixed anchors used for a reproducible cutoff estimate, not a
# benchmark or a claim that a particular model should know every event. They
# are kept in chronological order so answer evidence can narrow date bounds.
_EVENTS: tuple[dict[str, str], ...] = (
    {"id": "trump", "name": "唐纳德·特朗普就任美国总统", "date": "2025-01-20"},
    {"id": "germany", "name": "德国2025年联邦议院选举", "date": "2025-02-23"},
    {"id": "carney", "name": "马克·卡尼就任加拿大总理", "date": "2025-03-14"},
    {"id": "yoon", "name": "韩国宪法法院裁定尹锡悦弹劾案", "date": "2025-04-04"},
    {"id": "francis", "name": "教宗方济各逝世", "date": "2025-04-21"},
    {"id": "leo", "name": "利奥十四世当选教宗", "date": "2025-05-08"},
    {"id": "lee", "name": "李在明当选韩国总统", "date": "2025-06-03"},
    {"id": "japan", "name": "日本2025年参议院选举", "date": "2025-07-20"},
    {"id": "kirk", "name": "查理·柯克遇刺身亡", "date": "2025-09-10"},
    {"id": "takaichi_ldp", "name": "高市早苗当选自民党总裁", "date": "2025-10-04"},
    {"id": "takaichi_pm", "name": "高市早苗当选日本首相", "date": "2025-10-21"},
    {"id": "mamdani", "name": "佐赫兰·马姆达尼当选纽约市市长", "date": "2025-11-04"},
    {"id": "bulgaria", "name": "保加利亚加入欧元区并启用欧元", "date": "2026-01-01"},
    {"id": "olympics", "name": "米兰-科尔蒂纳冬奥会开幕式", "date": "2026-02-06"},
    {"id": "worldcup", "name": "2026年国际足联世界杯揭幕战", "date": "2026-06-11"},
    {"id": "us250", "name": "美国《独立宣言》发表250周年日", "date": "2026-07-04"},
)
_EVENT_BY_ID = {event["id"]: i for i, event in enumerate(_EVENTS)}
_START_EVENT = "mamdani"


@register
class KnowledgeCheck(Check):
    check_id = "knowledge"
    title = "知识时点估计"
    category = "capability"
    description = "用 2025–2026 年具名日期事件自适应估计知识边界；仅估计，不评分"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        cfg = ctx.check_cfg(self.check_id)
        try:
            max_questions = int(cfg.get("max_questions") or 10)
        except (TypeError, ValueError):
            max_questions = 10
        max_questions = min(10, max(1, max_questions))

        low_index, high_index = 0, len(_EVENTS) - 1
        lower_date, upper_date = date(2025, 1, 1), date(2026, 12, 31)
        rows: list[dict[str, Any]] = []
        first_index = _EVENT_BY_ID[_START_EVENT]

        for number in range(max_questions):
            if number == 0:
                event_index = first_index
            else:
                if low_index > high_index:
                    break
                event_index = (low_index + high_index) // 2
            event = _EVENTS[event_index]
            options, correct_letter = _make_options(ctx, event_index)
            prompt = _question(event, options)
            try:
                response = await ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=[ChatMessage(role="user", content=prompt)],
                    temperature=0.0,
                    max_tokens=48,
                    response_format_json=True,
                    purpose=f"knowledge:{event['id']}",
                    tags={"event": event["id"], "question": number + 1},
                ), est_tokens=100)
            except Exception as exc:
                rows.append({"event": event["id"], "date": event["date"],
                             "state": "missing", "reason": f"{type(exc).__name__}: {exc}"})
                break

            if not response.ok:
                rows.append({"event": event["id"], "date": event["date"],
                             "state": "missing", "reason": response.error or "request failed"})
                break
            choice = _parse_choice(response.text)
            if choice is None:
                rows.append({"event": event["id"], "date": event["date"],
                             "state": "missing", "reason": "response was not strict choice JSON",
                             "response_excerpt": (response.text or "")[:160]})
                break

            known = choice == correct_letter
            row = {"event": event["id"], "date": event["date"],
                   "state": "known" if known else "not_recalled",
                   "choice": choice}
            rows.append(row)
            if known:
                lower_date = max(lower_date, date.fromisoformat(event["date"]))
                low_index = event_index + 1
            else:
                upper_date = min(upper_date, date.fromisoformat(event["date"]))
                high_index = event_index - 1

        estimate = _midpoint(lower_date, upper_date)
        metrics = {
            "questions_asked": len(rows),
            "max_questions": max_questions,
            "first_anchor": _START_EVENT,
            "estimated_cutoff": estimate.isoformat(),
            "lower_bound": lower_date.isoformat(),
            "upper_bound": upper_date.isoformat(),
            "events_known": [row["event"] for row in rows if row["state"] == "known"],
            "events_not_recalled": [row["event"] for row in rows
                                     if row["state"] == "not_recalled"],
            "events_missing": [row["event"] for row in rows if row["state"] == "missing"],
            "items": rows,
            "scored": False,
            "limitation": ("估计受事件记忆、题目误答及模型自述影响；未评分，不用于模型等级或替换判断。"),
        }
        confidence = min(0.65, 0.2 + 0.06 * sum(row["state"] != "missing" for row in rows))
        summary = (f"知识时点估计约为 {estimate.isoformat()}，"
                   f"可观测边界 {lower_date.isoformat()} 至 {upper_date.isoformat()}；"
                   "结果仅为近似日期估算。")
        return self.result(CheckStatus.INCONCLUSIVE, None, confidence,
                           summary, metrics, [], started, ctx)


def _make_options(ctx: CheckContext, target_index: int) -> tuple[dict[str, str], str]:
    target_date = _EVENTS[target_index]["date"]
    distractors = [event["date"] for i, event in enumerate(_EVENTS)
                   if i != target_index]
    # Sample three other timeline dates. All correct answers and options are
    # fixed facts; the seeded context RNG makes mocked runs reproducible.
    selected = ctx.rng.sample(distractors, min(3, len(distractors)))
    values = selected + [target_date]
    ctx.rng.shuffle(values)
    labels = "ABCD"
    options = {labels[i]: values[i] for i in range(len(values))}
    correct = labels[values.index(target_date)]
    return options, correct


def _question(event: dict[str, str], options: dict[str, str]) -> str:
    choices = "\n".join(f"{letter}) {value}" for letter, value in options.items())
    return (f"以下哪个日期对应“{event['name']}”？\n{choices}\n"
            "请选择准确日期。只返回包含一个键的 JSON 对象，"
            '格式如：{"choice":"A"}。')


def _parse_choice(text: str) -> str | None:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key, value in pairs:
            if key in payload:
                raise ValueError("duplicate JSON key")
            payload[key] = value
        return payload

    try:
        payload = json.loads(text or "", object_pairs_hook=unique_pairs,
                             parse_constant=lambda value: (_ for _ in ()).throw(
                                 ValueError(f"invalid JSON constant: {value}")))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"choice"}:
        return None
    choice = payload.get("choice")
    if type(choice) is not str or choice not in "ABCD" or len(choice) != 1:
        return None
    return choice


def _midpoint(lower: date, upper: date) -> date:
    if upper < lower:
        # Defensive fallback: monotonic bounds should not cross in a valid run.
        return lower
    return lower + timedelta(days=(upper - lower).days // 2)
