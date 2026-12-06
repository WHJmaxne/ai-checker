"""Evidence-based live web-search capability probe for the latest Go release.

Only a protocol with an explicit browsing tool is queried. A prose claim that
search occurred is not accepted as execution evidence; the provider response
must expose ``WebSearchCompleted`` and a non-empty ``SearchURLs`` list.
"""
from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlparse

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from .base import Check, CheckContext, register


_GO_VERSION = re.compile(r"(?i)\b(?:go\s*)?(1\.\d+(?:\.\d+)?)\b")


@register
class WebCheck(Check):
    check_id = "web"
    title = "联网检索与来源证据"
    category = "capability"
    description = "通过显式浏览执行标志和来源 URL 检查最新 Go 稳定版检索证据"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        protocol = ctx.spec.protocol
        metrics: dict[str, Any] = {
            "protocol": protocol.value,
            "web_search_completed": None,
            "search_urls": [],
            "release_version": None,
            "scored": False,
        }
        # OpenAI Chat Completions has no standardized browsing tool surface.
        # Do not ask it to browse or treat a textual assertion as tool evidence.
        if protocol == Protocol.OPENAI_CHAT:
            metrics["availability"] = "unknown_no_standardized_browsing_interface"
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.0,
                               "当前协议没有标准化的浏览接口，联网能力未知",
                               metrics, [], started, ctx)
        if protocol != Protocol.ANTHROPIC_MESSAGES:
            metrics["availability"] = "unknown_no_standardized_browsing_interface"
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.0,
                               "当前协议没有标准化的浏览接口，联网能力未知",
                               metrics, [], started, ctx)

        req = ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(
                role="user",
                content=("Use web search to identify the latest stable Go programming-language "
                         "release as of today. Report its version and release date, and cite the "
                         "source URLs returned by search. Do not guess or claim a search ran "
                         "unless it actually completed."),
            )],
            temperature=0.0,
            max_tokens=500,
            purpose="web:latest_go_release",
            extra={"raw_body": {
                "tools": [{"type": "web_search_20250305", "name": "web_search",
                           "max_uses": 3}],
                "tool_choice": {"type": "any"},
            }},
        )
        response = await ctx.chat(req, est_tokens=700)
        if not response.ok:
            metrics.update({"availability": "probe_failed", "error": response.error})
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.1,
                               "联网检索探针未能完成", metrics, [], started, ctx)

        raw = response.raw_response if isinstance(response.raw_response, dict) else {}
        completed = raw.get("WebSearchCompleted")
        urls = _search_urls(raw.get("SearchURLs"))
        metrics.update({
            "availability": "available",
            "web_search_completed": completed if type(completed) is bool else None,
            "search_urls": urls,
            "answer_excerpt": (response.text or "")[:500],
        })
        if completed is not True or not urls:
            metrics["evidence_state"] = "missing_execution_or_sources"
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               "未取得明确的搜索完成标志及来源 URL",
                               metrics, [], started, ctx)

        match = _GO_VERSION.search(response.text or "")
        if not match:
            metrics["evidence_state"] = "search_proved_answer_unusable"
            finding = self.finding(
                self.check_id, Severity.LOW, "capability",
                "已执行检索但未报告可识别的 Go 版本",
                detail="存在明确搜索执行和来源 URL，但答案没有可识别的 Go 版本号。",
                evidence={"search_urls": urls, "answer_excerpt": metrics["answer_excerpt"]},
                weight=0.3,
            )
            return self.result(CheckStatus.WARN, None, 0.55,
                               "检索已执行并有来源，但未给出可识别的 Go 版本",
                               metrics, [finding], started, ctx)

        version = match.group(1)
        metrics.update({"release_version": version, "evidence_state": "execution_and_sources_present"})
        return self.result(
            CheckStatus.PASS, None, 0.7,
            f"联网检索返回 Go {version} 并附有明确来源 URL；版本时效性未独立核验",
            metrics, [], started, ctx,
        )


def _search_urls(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    urls: list[str] = []
    for item in value:
        if isinstance(item, str):
            url = item.strip()
        elif isinstance(item, dict):
            url = str(item.get("url") or item.get("URL") or "").strip()
        else:
            continue
        parsed = urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            urls.append(url)
    # Keep source evidence bounded and stable in reports.
    return list(dict.fromkeys(urls))[:20]
