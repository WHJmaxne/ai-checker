from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.deepseek_official import DeepSeekOfficialCheck
from aichecker.checks.kimi_kvv import KimiKVVCheck
from aichecker.config import Config
from aichecker.models import ProbeResponse, TargetSpec, Usage
from aichecker.probes.client import ProbeClient


class DeepSeekMock:
    def __init__(self):
        self.calls = []
        self._client = SearchSession()

    def auth_headers(self, protocol):
        return {"Content-Type": "application/json"}

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        purpose = req.purpose.removeprefix("deepseek_official:")
        if purpose == "logprobs":
            usage = {"prompt_cache_hit_tokens": 12, "prompt_cache_miss_tokens": 8,
                     "prompt_tokens": 20}
            return ProbeResponse(ok=True, text="Paris", usage=Usage(prompt_tokens=20, raw=usage),
                                 raw_response={"choices": [{"logprobs": {
                                     "content": [{"token": "Paris", "logprob": -0.1}]}}],
                                     "usage": usage, "system_fingerprint": "a" * 32})
        if purpose.startswith("usage_cache_fields:"):
            usage = {"prompt_cache_hit_tokens": 12, "prompt_cache_miss_tokens": 8}
            return ProbeResponse(ok=True, usage=Usage(prompt_tokens=20, raw=usage),
                                 raw_response={"usage": usage})
        if purpose == "tool_call_id":
            call = {"id": "call_3_Abcdefgh-1", "type": "function",
                    "function": {"name": "get_weather", "arguments": "{\"location\":\"San Francisco\"}"}}
            return ProbeResponse(ok=True, raw_response={"choices": [{"message": {"tool_calls": [call]}}]})
        if purpose.startswith("param:"):
            variant = purpose.split(":", 1)[1]
            marker = {
                "temperature_99": "temperature must be in [0, 2]",
                "top_p_5": "top_p must be in (0, 1.0]",
                "n_2": "only n = 1 is supported",
                "max_tokens_0": "max_tokens must be in range",
            }[variant]
            return ProbeResponse(ok=False, http_status=400,
                                 error=f"{marker}; request_id=req_123", error_kind="http_error")
        if purpose == "sse_wire":
            usage = {"prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 3}
            return ProbeResponse(ok=True, stream_chunks=2,
                                 usage=Usage(prompt_tokens=5, raw=usage),
                                 raw_response={"_stream_done": True, "usage": usage})
        raise AssertionError(f"unexpected mock purpose: {req.purpose}")


class SearchSession:
    def __init__(self):
        self.calls = []

    async def post(self, endpoint, *, headers, json):
        self.calls.append((endpoint, headers, json))
        return SearchResponse()


class SearchResponse:
    status_code = 200
    text = ""

    @staticmethod
    def json():
        return {"results": [{"title": "mock result", "url": "https://mock.invalid"}]}


class KimiMock:
    def __init__(self, *, delay: float = 0.002, responses=None):
        self.calls = []
        self.delay = delay
        self.responses = responses or {}
        self.active = 0
        self.max_active = 0

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            purpose = req.purpose.removeprefix("kimi_kvv:")
            body = req.extra.get("raw_body", {})
            if purpose in self.responses:
                response = self.responses[purpose]
                if isinstance(response, list):
                    return response.pop(0)
                return response
            if purpose.startswith("param_bounds:"):
                return ProbeResponse(ok=False, http_status=400, error="invalid parameter",
                                     error_kind="http_error")
            if purpose.startswith("immutable_params:"):
                # Classification follows HTTP evidence, not request echoes or
                # an arbitrary response-text canary.
                return ProbeResponse(ok=False, http_status=400, error="locked parameter",
                                     request={"body": {"top_p": 0.1, "presence_penalty": -0.5}})
            if purpose == "tool_name_128":
                name = body["tools"][0]["function"]["name"]
                call = {"id": "call_tool_abcdefgh", "type": "function",
                        "function": {"name": name, "arguments": "{}"}}
                return ProbeResponse(ok=True,
                                     raw_response={"choices": [{"message": {"tool_calls": [call]}}]})
            if purpose == "schema_pattern":
                call = {"id": "call_stream_abcdefgh", "type": "function",
                        "function": {"name": "semantic_search_metrics",
                                     "arguments": json.dumps({"keyword": "消耗", "model_name": "客户视角全流量转化表"})}}
                return ProbeResponse(ok=True, stream_chunks=3,
                                     raw_response={"choices": [{"message": {"tool_calls": [call]}}]})
            if purpose.startswith("toolcall_reject:"):
                return ProbeResponse(ok=False, http_status=400, error="invalid tool call history",
                                     error_kind="http_error")
            if purpose == "tool_choice_none":
                return ProbeResponse(ok=True, text="OK", raw_response={"choices": [{"message": {"content": "OK"}}]})
            if purpose == "response_format:strict_json_positive":
                return ProbeResponse(ok=True, text='{"city":"Beijing","temperature":20}')
            if purpose == "response_format:bogus_schema_negative":
                return ProbeResponse(ok=False, http_status=400, error="invalid type",
                                     error_kind="http_error")
            if purpose == "prompt_tokens:reference_91":
                return ProbeResponse(ok=True, stream_chunks=2, usage=Usage(prompt_tokens=91))
            if purpose == "prompt_tokens:reference_36":
                return ProbeResponse(ok=True, stream_chunks=2, usage=Usage(prompt_tokens=36))
            if purpose == "prompt_tokens:sanity":
                return ProbeResponse(ok=True, stream_chunks=2, usage=Usage(prompt_tokens=12))
            if purpose == "thinking_stop":
                return ProbeResponse(ok=True, text="<block>no", finish_reason="stop")
            if purpose == "dynamic_tools":
                first_tool = body["messages"][0]["tools"][0]["function"]["name"]
                call = {"id": "call_dynamic_abcdefgh", "type": "function",
                        "function": {"name": first_tool, "arguments": "{\"city\":\"Beijing\"}"}}
                return ProbeResponse(ok=True, raw_response={"choices": [{"message": {"tool_calls": [call]}}]})
            raise AssertionError(f"unexpected mock purpose: {req.purpose}")
        finally:
            self.active -= 1


def _context(client, model: str, *, budget=None, extra=None, family=None):
    cfg = Config({"checks": {}, "thresholds": {}})
    declared_family = family if family is not None else (
        "deepseek" if "deepseek" in model.casefold() else "kimi" if "kimi" in model.casefold() else "")
    spec = TargetSpec(model=model, base_url="https://mock.invalid/v1",
                      declared_family=declared_family)
    return CheckContext(spec, client, cfg, store=None,
                        budget=budget or Budget(100, 100_000), extra=extra)


def test_deepseek_official_probe_set_uses_raw_body_and_bounded_search_route():
    client = DeepSeekMock()
    context = _context(client, "deepseek-chat", extra={"prior_results": {
        "web_search": {"status": "pass", "summary": "mocked earlier search", "metrics": {"search": {"hits": 1}}}
    }})

    result = asyncio.run(DeepSeekOfficialCheck().run(context))

    assert result.metrics["verdict"] == "official"
    assert result.metrics["heuristic"] is True
    assert len(result.metrics["checks"]) == 7
    assert result.metrics["checks"]["param_variants"]["verdict"] == "official"
    assert result.metrics["checks"]["tool_call_id"]["verdict"] == "official"
    fingerprint = result.metrics["checks"]["system_fingerprint"]
    assert fingerprint["verdict"] == "official"
    assert fingerprint["soft"] is True
    assert fingerprint["evidence_strength"] == "soft"
    assert fingerprint["known_baseline_match"] is None
    assert result.metrics["checks"]["native_search"]["prior_search_evidence"][0]["check_id"] == "web_search"
    params = {req.purpose.rsplit(":", 1)[-1]: req.extra["raw_body"]
              for req in client.calls if ":param:" in req.purpose}
    assert params["temperature_99"]["temperature"] == 99
    assert params["top_p_5"]["top_p"] == 5
    assert params["n_2"]["n"] == 2
    assert params["max_tokens_0"]["max_tokens"] == 0
    assert all("model" in body and body["messages"][0]["content"] == "hi"
               for body in params.values())
    logprobs = next(req for req in client.calls if req.purpose.endswith(":logprobs"))
    assert logprobs.messages[0].content == "Complete with one word only: The capital of France is"
    assert logprobs.max_tokens == 24 and logprobs.temperature == 0
    assert logprobs.extra["raw_body"] == {"logprobs": True, "top_logprobs": 5}
    tool_call = next(req for req in client.calls if req.purpose.endswith(":tool_call_id"))
    tool_spec = tool_call.extra["raw_body"]["tools"][0]["function"]
    assert tool_spec["name"] == "get_weather"
    assert tool_call.messages[0].content == "Call get_weather for Tokyo now."
    assert client._client.calls[0][0] == "https://mock.invalid/v1/tools/search"
    assert client._client.calls[0][2] == {
        "query": "DeepSeek", "count": 1, "need_content": False}
    assert result.requests_used == len(client.calls) + 1


def test_deepseek_missing_evidence_and_budget_exhaustion_remain_unknown():
    client = DeepSeekMock()
    result = asyncio.run(DeepSeekOfficialCheck().run(
        _context(client, "deepseek-chat", budget=Budget(0, 0))))

    assert result.metrics["verdict"] == "unknown"
    assert all(item["verdict"] == "unknown" for item in result.metrics["checks"].values())
    assert result.requests_used == 0
    assert client._client.calls == []


def test_deepseek_fingerprint_is_only_hard_evidence_when_matching_known_baseline():
    client = DeepSeekMock()
    context = _context(client, "deepseek-chat", extra={
        "deepseek_system_fingerprint_baseline": "a" * 32})

    finding = DeepSeekOfficialCheck()._system_fingerprint(
        context, {"system_fingerprint": "a" * 32}, {}, {})

    assert finding["verdict"] == "official"
    assert finding["evidence_strength"] == "baseline"
    assert finding["known_baseline_match"] is True


def test_deepseek_provider_check_skips_unrelated_targets_without_probes():
    client = DeepSeekMock()
    result = asyncio.run(DeepSeekOfficialCheck().run(
        _context(client, "gpt-4o-mini", family="openai")))

    assert result.status.value == "skipped"
    assert result.metrics["skipped"] is True
    assert client.calls == []
    assert client._client.calls == []


def test_kimi_kvv_baselines_are_mocked_and_never_exceed_four_in_flight():
    client = KimiMock()
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k3")))

    assert result.metrics["verdict"] == "verified"
    assert result.metrics["model_is_k3"] is True
    assert len(result.metrics["checks"]) == 10
    assert all(item["verdict"] == "verified" for item in result.metrics["checks"].values())
    assert result.metrics["hard_total"] == result.metrics["hard_passed"] == 9
    assert result.metrics["hard_failed"] == 0
    assert result.metrics["total"] == result.metrics["passed"] == 10
    assert result.metrics["vendor_mode"] == "official_1p"
    assert client.max_active <= 4
    assert len(client.calls) == result.requests_used == 17
    assert all(req.max_tokens <= 96 and req.temperature is None for req in client.calls)
    immutable = [req for req in client.calls if ":immutable_params:" in req.purpose]
    assert [req.extra["raw_body"] for req in immutable] == [
        {"top_p": 0.8}, {"presence_penalty": 0.5}]
    assert result.metrics["checks"]["immutable_params"]["evidence_scope"] == "upstream_response"
    assert result.metrics["checks"]["immutable_params"]["soft"] is True
    assert result.metrics["checks"]["immutable_params"]["verdict"] == "verified"
    params = [req for req in client.calls if ":param_bounds:" in req.purpose]
    assert [req.extra["raw_body"] for req in params] == [
        {"temperature": -0.1}, {"top_p": 1.5}, {"n": 0}]
    assert all(req.max_tokens == 8 and req.messages[0].content == "Say OK." for req in params)
    tool_name = next(req for req in client.calls if req.purpose.endswith(":tool_name_128"))
    name = tool_name.extra["raw_body"]["tools"][0]["function"]["name"]
    assert name == "tool" + "a" * 124
    assert tool_name.extra["raw_body"]["tool_choice"] == "required"
    assert tool_name.extra["raw_body"]["tools"][0]["function"]["parameters"] == {
        "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
    assert result.metrics["checks"]["tool_name_128"]["verdict"] == "verified"
    schema = next(req for req in client.calls if req.purpose.endswith(":schema_pattern"))
    schema_body = schema.extra["raw_body"]
    assert schema_body["tools"][0]["function"]["name"] == "semantic_search_metrics"
    properties = schema_body["tools"][0]["function"]["parameters"]["properties"]
    assert properties["keyword"]["pattern"] == r"\S"
    assert properties["keyword"]["minLength"] == 1
    assert "pattern" not in properties["model_name"]
    assert schema_body["tool_choice"] == "required" and schema.stream
    assert schema_body["stream_options"] == {"include_usage": True}
    assert schema.messages[0].content == (
        "请调用 semantic_search_metrics 工具查询指标：keyword 传「消耗」，model_name 传「客户视角全流量转化表」。两个参数都必须传完整字符串，不要只传首字。")
    assert result.metrics["checks"]["schema_pattern"]["expected_args"] == {
        "keyword": "消耗", "model_name": "客户视角全流量转化表"}
    assert result.metrics["checks"]["prompt_tokens"]["expected_prompt_tokens"] == [91, 36]
    prompt_requests = [req for req in client.calls if ":prompt_tokens:" in req.purpose]
    assert [[m.model_dump() for m in req.messages] for req in prompt_requests] == [
        [{"role": "user", "content": "Hello, how are you?"}],
        [{"role": "system", "content": "你是一个简洁、准确的助手。"}, {"role": "user", "content": "你好"}]]
    assert [req.extra["raw_body"]["reasoning_effort"] for req in prompt_requests] == ["max", "none"]
    assert all(req.stream and req.max_tokens == 16 and
               req.extra["raw_body"]["stream_options"] == {"include_usage": True}
               for req in prompt_requests)
    reject_cases = result.metrics["checks"]["toolcall_reject"]["cases"]
    assert [case["case"] for case in reject_cases] == [
        "missing_function_name", "required_empty_tools", "bogus_tool_choice"]
    reject_requests = [req for req in client.calls if ":toolcall_reject:" in req.purpose]
    bodies = [req.extra["raw_body"] for req in reject_requests]
    assert "name" not in bodies[0]["messages"][1]["tool_calls"][0]["function"]
    assert bodies[0]["messages"][2] == {"role": "tool", "tool_call_id": ":1", "content": "ok"}
    assert bodies[0]["tools"][0]["function"]["name"] == "get_weather"
    assert bodies[0]["tool_choice"] == "auto"
    assert bodies[1]["tools"] == [] and bodies[1]["tool_choice"] == "required"
    assert bodies[2]["tool_choice"] == "bogus"
    assert all(req.max_tokens == 8 for req in reject_requests)
    none = next(req for req in client.calls if req.purpose.endswith(":tool_choice_none"))
    assert none.messages[0].content == "请查一下北京的天气。"
    negative = next(req for req in client.calls if req.purpose.endswith(":bogus_schema_negative"))
    assert negative.extra["raw_body"] == {"response_format": {"type": "bogus"}}
    stop = next(req for req in client.calls if req.purpose.endswith(":thinking_stop"))
    assert stop.stream and stop.messages[0].content == "Reply with exactly <block>no</block>."
    assert "thinking" not in stop.extra["raw_body"]
    dynamic = next(req for req in client.calls if req.purpose.endswith(":dynamic_tools"))
    assert "tools" not in dynamic.extra["raw_body"]
    assert dynamic.extra["raw_body"]["messages"][0]["tools"][0]["function"]["name"] == "get_weather"
    assert dynamic.extra["raw_body"]["tool_choice"] == "required"
    assert dynamic.messages[0].role == "system"


def test_kimi_non_k3_skips_dynamic_tools_and_uses_token_sanity_bounds():
    client = KimiMock()
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k2")))

    assert result.metrics["model_is_k3"] is False
    assert result.metrics["checks"]["dynamic_tools"]["skipped"] is True
    assert not any(req.purpose.endswith(":dynamic_tools") for req in client.calls)
    assert result.metrics["checks"]["prompt_tokens"]["expected_prompt_tokens"] == [None]
    assert result.metrics["checks"]["prompt_tokens"]["verdict"] == "verified"
    assert result.metrics["checks"]["thinking_stop"]["soft"] is True
    assert result.metrics["hard_total"] == 7


def test_kimi_provider_check_skips_unrelated_targets_without_probes():
    client = KimiMock(delay=0)
    result = asyncio.run(KimiKVVCheck().run(
        _context(client, "gpt-4o-mini", family="openai")))

    assert result.status.value == "skipped"
    assert result.metrics["skipped"] is True
    assert client.calls == []


def test_kimi_budget_exhaustion_is_unknown_not_a_failed_vendor_verdict():
    client = KimiMock(delay=0)
    result = asyncio.run(KimiKVVCheck().run(
        _context(client, "kimi-k3", budget=Budget(0, 0))))

    assert result.metrics["verdict"] == "unknown"
    assert result.requests_used == 0
    assert result.metrics["checks"]["prompt_tokens"]["verdict"] == "unknown"
    assert result.metrics["hard_total"] == result.metrics["hard_failed"] == 0
    assert result.findings == []
    assert client.calls == []


def _kimi_case(method, client, *, model="kimi-k3", budget=None, k3=None):
    async def run():
        args = (_context(client, model, budget=budget), asyncio.Semaphore(4))
        if k3 is not None:
            args += (k3,)
        return await getattr(KimiKVVCheck(), method)(*args)
    return asyncio.run(run())


def _tool_response(name, arguments):
    return ProbeResponse(ok=True, http_status=200, raw_response={"choices": [{"message": {
        "tool_calls": [{"type": "function", "function": {
            "name": name, "arguments": arguments}}]}}]})


@pytest.mark.parametrize("items, verdict, hard_total, hard_failed", [
    ([{"verdict": "failed"}], "suspicious", 1, 1),
    ([{"verdict": "suspicious"}], "suspicious", 1, 1),
    ([{"verdict": "failed"}, {"verdict": "suspicious"}], "failed", 2, 2),
    ([{"verdict": "verified"}] * 2, "unknown", 2, 0),
    ([{"verdict": "verified"}] * 3, "verified", 3, 0),
    ([{"verdict": "verified"}] * 3 + [
        {"verdict": "failed", "soft": True},
        {"verdict": "failed", "skipped": True}], "verified", 3, 0),
    ([{"verdict": "verified"}] * 2 + [
        {"verdict": "verified", "soft": True}], "unknown", 2, 0),
    ([{"verdict": "failed", "softland_detected": True}], "failed", 1, 1),
])
def test_kimi_aggregation_counts_only_observed_nonsoft_checks(
        monkeypatch, items, verdict, hard_total, hard_failed):
    check = KimiKVVCheck()
    # immutable_params is always soft; place supplied cases on hard probes.
    methods = ["_param_bounds", "_tool_name_128", "_schema_pattern", "_toolcall_reject",
               "_tool_choice_none", "_response_format", "_prompt_tokens", "_thinking_stop",
               "_dynamic_tools", "_immutable_params"]
    for index, method in enumerate(methods):
        item = dict(items[index]) if index < len(items) else {"verdict": "unknown"}

        async def stub(*args, item=item):
            return item

        monkeypatch.setattr(check, method, stub)
    client = KimiMock(delay=0)
    result = asyncio.run(check.run(_context(client, "kimi-k3")))
    assert result.metrics["verdict"] == verdict
    assert result.metrics["hard_total"] == hard_total
    assert result.metrics["hard_failed"] == hard_failed
    assert result.metrics["hard_passed"] == hard_total - hard_failed
    assert len(result.findings) == hard_failed
    assert client.calls == []


@pytest.mark.parametrize("accepted, marker, verdict, softland", [
    (1, None, "suspicious", False),
    (2, None, "failed", True),
    (1, {"_bad_request_softland": True}, "failed", True),
    (1, {"id": "badreq-123"}, "failed", True),
])
def test_kimi_invalid_parameter_acceptance_and_softland(accepted, marker, verdict, softland):
    purposes = ["param_bounds:temperature_negative", "param_bounds:top_p_over_one"]
    client = KimiMock(delay=0, responses={
        purpose: ProbeResponse(ok=True, http_status=200, raw_response=marker)
        for purpose in purposes[:accepted]})
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k3")))
    assert result.metrics["verdict"] == verdict
    assert result.metrics["hard_failed"] == 1
    assert result.metrics["softland_detected"] is softland


@pytest.mark.parametrize("status", [401, 403, 408, 429, 500, 502, 503, 504])
def test_kimi_parameter_errors_do_not_fabricate_acceptance_or_rejection(status):
    client = KimiMock(delay=0, responses={
        "param_bounds:temperature_negative": ProbeResponse(ok=False, http_status=status)})
    result = _kimi_case("_param_bounds", client)
    assert result["verdict"] == "unknown"
    assert result["softland_detected"] is False


@pytest.mark.parametrize("statuses, verdict, mode", [
    ((400, 422), "verified", "official_1p"),
    ((200, 422), "verified", "official_1p"),
    ((200, 200), "suspicious", "opensource_3p"),
    ((503, 503), "unknown", None),
])
def test_kimi_immutable_parameters_are_independent_soft_http_evidence(statuses, verdict, mode):
    client = KimiMock(delay=0, responses={
        f"immutable_params:{name}": ProbeResponse(ok=status == 200, http_status=status,
                                                 text="not a canary", request={"body": {}})
        for name, status in zip(("top_p", "presence_penalty"), statuses)})
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k3")))
    item = result.metrics["checks"]["immutable_params"]
    assert item["verdict"] == verdict and item["vendor_mode"] == mode
    assert item["soft"] is True
    assert result.metrics["verdict"] == "verified"
    assert result.metrics["hard_total"] == 9
    assert result.findings == []


@pytest.mark.parametrize("offset, verdict, mode", [
    (-1, "suspicious", None), (0, "verified", "official_1p"),
    (1, "verified", "official_1p"), (2, "verified", "official_1p"),
    (3, "verified", None), (4, "verified", "opensource_3p"),
    (5, "verified", "opensource_3p"), (6, "verified", "opensource_3p"),
    (7, "suspicious", None),
])
def test_kimi_k3_token_tolerance_matches_both_source_ranges(offset, verdict, mode):
    client = KimiMock(delay=0, responses={
        f"prompt_tokens:reference_{expected}": ProbeResponse(
            ok=True, usage=Usage(prompt_tokens=expected + offset)) for expected in (91, 36)})
    result = _kimi_case("_prompt_tokens", client, k3=True)
    assert result["verdict"] == verdict
    assert result["vendor_mode"] == mode
    assert [row["accepted_prompt_tokens"] for row in result["observations"]] == [[91, 97], [36, 42]]


@pytest.mark.parametrize("tokens, verdict", [(1, "verified"), (12, "verified"),
                                              (120, "verified"), (121, "suspicious"),
                                              (0, "unknown"), (None, "unknown")])
def test_kimi_non_k3_prompt_usage_is_sanity_only(tokens, verdict):
    client = KimiMock(delay=0, responses={"prompt_tokens:sanity": ProbeResponse(
        ok=True, usage=Usage(prompt_tokens=tokens))})
    result = _kimi_case("_prompt_tokens", client, model="kimi-k2.5", k3=False)
    assert result["verdict"] == verdict
    assert len(client.calls) == 1
    assert "reasoning_effort" not in client.calls[0].extra["raw_body"]


@pytest.mark.parametrize("response", [ProbeResponse(ok=True),
    ProbeResponse(ok=True, usage=Usage(prompt_tokens=0)),
    ProbeResponse(ok=False, http_status=429),
    ProbeResponse(ok=False, error_kind="budget")])
def test_kimi_partial_k3_token_evidence_stays_unknown(response):
    client = KimiMock(delay=0, responses={"prompt_tokens:reference_36": response})
    result = _kimi_case("_prompt_tokens", client, k3=True)
    assert result["verdict"] == "unknown"
    assert result["observations"][0]["verdict"] == "verified"


@pytest.mark.parametrize("max_requests, verdict", [(2, "unknown"), (3, "verified")])
def test_kimi_think_off_alias_retry_is_bounded_and_budgeted(max_requests, verdict):
    client = KimiMock(delay=0, responses={"prompt_tokens:reference_36": [
        ProbeResponse(ok=False, http_status=422, error="reasoning_effort unsupported"),
        ProbeResponse(ok=True, usage=Usage(prompt_tokens=36))]})
    result = _kimi_case("_prompt_tokens", client, k3=True, budget=Budget(max_requests, 10000))
    assert result["verdict"] == verdict
    assert len(client.calls) == max_requests
    assert result["observations"][1]["thinking_disabled_fallback"] is True
    if max_requests == 3:
        body = client.calls[-1].extra["raw_body"]
        assert body["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in body


@pytest.mark.parametrize("name, arguments, verdict", [
    ("semantic_search_metrics", '{"keyword":"消耗","model_name":"客户视角全流量转化表"}', "verified"),
    ("semantic_search_metrics", '{"keyword":"消耗","model_name":"客户视角全流量转化表","extra":1}', "verified"),
    ("semantic_search_metrics", '{"keyword":"消","model_name":"客户视角全流量转化表"}', "failed"),
    ("semantic_search_metrics", '{"keyword":"消耗","model_name":"客"}', "failed"),
    ("wrong_tool", '{"keyword":"消耗","model_name":"客户视角全流量转化表"}', "failed"),
    ("semantic_search_metrics", "{", "failed"),
])
def test_kimi_schema_checks_full_chinese_values_and_tool_name(name, arguments, verdict):
    client = KimiMock(delay=0, responses={"schema_pattern": _tool_response(name, arguments)})
    result = _kimi_case("_schema_pattern", client)
    assert result["verdict"] == verdict


@pytest.mark.parametrize("arguments", ["{", "[]", '"text"'])
def test_kimi_long_tool_name_requires_json_object_arguments(arguments):
    client = KimiMock(delay=0, responses={"tool_name_128": _tool_response("tool" + "a" * 124, arguments)})
    assert _kimi_case("_tool_name_128", client)["verdict"] == "failed"


@pytest.mark.parametrize("content, finish, verdict", [
    ("<block>no", "stop", "verified"),
    ("no", "stop", "verified"),
    ("<block>no</block>", "stop", "failed"),
    ("<think>no</think>", "stop", "failed"),
    ("", "stop", "unknown"),
    ("", "length", "unknown"),
    ("<block>", "length", "unknown"),
    ("OK", "stop", "failed"),
])
def test_kimi_stop_checks_content_and_never_passes_empty_answers(content, finish, verdict):
    client = KimiMock(delay=0, responses={"thinking_stop": ProbeResponse(
        ok=True, text=content, reasoning_text="private reasoning", finish_reason=finish)})
    assert _kimi_case("_thinking_stop", client)["verdict"] == verdict


@pytest.mark.parametrize("content, verdict", [
    ('{"city":"Beijing","temperature":20}', "verified"),
    ('{"city":"Beijing","temperature":true}', "failed"),
    ('{"city":"Beijing","temperature":NaN}', "failed"),
    ('{"city":"","temperature":20}', "failed"),
    ('{"city":"Beijing","temperature":20,"extra":1}', "failed"),
    ('{"answer":"OK"}', "failed"),
    ("", "unknown"),
])
def test_kimi_weather_schema_conformance(content, verdict):
    client = KimiMock(delay=0, responses={"response_format:strict_json_positive": ProbeResponse(ok=True, text=content)})
    assert _kimi_case("_response_format", client)["verdict"] == verdict


def test_kimi_moonshot_legacy_soft_failures_do_not_penalize_hard_verdict():
    client = KimiMock(delay=0, responses={
        "tool_name_128": ProbeResponse(ok=False, http_status=400),
        "response_format:strict_json_positive": ProbeResponse(ok=False, http_status=422),
        "thinking_stop": ProbeResponse(ok=True, text="<think>no</think>", finish_reason="stop")})
    result = asyncio.run(KimiKVVCheck().run(_context(client, "moonshot-v1-8k")))
    assert result.metrics["model_generation"] == "moonshot-v1"
    assert result.metrics["verdict"] == "verified"
    assert result.metrics["hard_total"] == 5
    assert result.metrics["hard_failed"] == 0
    assert result.findings == []


@pytest.mark.parametrize("model, generation", [("moonshotai/K3-preview", "k3"),
    ("kimi-k3", "k3"), ("kimi-k2.5", "k2.5+"), ("kimi-k2-thinking", "k2.5+"),
    ("kimi-k2", "k2"), ("moonshot-v1-8k", "moonshot-v1")])
def test_kimi_generation_matches_source(model, generation):
    result = asyncio.run(KimiKVVCheck().run(_context(KimiMock(delay=0), model)))
    assert result.metrics["model_generation"] == generation
    assert result.metrics["model_is_k3"] is (generation == "k3")


def test_kimi_raw_stream_evidence_limitation_is_explicit_and_unknown():
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["stream_options"] == {"include_usage": True}
        # A valid SSE tool call and Kimi-native choices[].usage are deliberately
        # supplied: the shared transport currently does not preserve either.
        chunks = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                "name": "semantic_search_metrics", "arguments": '{"keyword":"消耗",'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                "arguments": '"model_name":"客户视角全流量转化表"}'}}]},
                "finish_reason": "tool_calls", "usage": {"prompt_tokens": 91}}]},
        ]
        wire = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=wire, headers={"content-type": "text/event-stream"})

    async def run():
        context = _context(None, "kimi-k3")
        client = ProbeClient(context.spec)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as session:
            client._client = session
            context.client = client
            check = KimiKVVCheck()
            schema = await check._schema_pattern(context, asyncio.Semaphore(4))
            prompt = await check._prompt_tokens(context, asyncio.Semaphore(4), True)
            return schema, prompt

    schema, prompt = asyncio.run(run())
    assert schema["verdict"] == prompt["verdict"] == "unknown"
    assert schema["limitation"] == "raw_stream_tool_calls_unavailable"
    assert schema["stream_chunks"] == 2
    assert all(row["reported_prompt_tokens"] is None for row in prompt["observations"])
    assert len(requests) == 3


def test_kimi_empty_success_responses_remain_unknown_not_verified_or_failed():
    class EmptyMock:
        def __init__(self):
            self.calls = []

        async def chat(self, req, recorder=None):
            self.calls.append(req)
            if ":param_bounds:" in req.purpose or ":toolcall_reject:" in req.purpose:
                return ProbeResponse(ok=False, error_kind="timeout")
            if ":immutable_params:" in req.purpose or ":bogus_schema_negative" in req.purpose:
                return ProbeResponse(ok=False, error_kind="timeout")
            return ProbeResponse(ok=True, http_status=200, finish_reason="stop",
                                 raw_response={"_stream_buffer_bytes": 20})

    client = EmptyMock()
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k3")))
    assert result.metrics["verdict"] == "unknown"
    assert result.metrics["hard_total"] == result.metrics["hard_failed"] == 0
    assert result.findings == []
    assert len(client.calls) == 17


def test_kimi_none_finish_reason_alone_catches_forbidden_tool_call():
    client = KimiMock(delay=0, responses={"tool_choice_none": ProbeResponse(
        ok=True, finish_reason="tool_calls", raw_response={"choices": [{"message": {}}]})})
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k3")))
    assert result.metrics["checks"]["tool_choice_none"]["verdict"] == "failed"
    assert result.metrics["verdict"] == "suspicious"
    assert result.metrics["hard_failed"] == 1


def test_kimi_two_visible_hard_failures_fail_overall():
    client = KimiMock(delay=0, responses={
        "tool_name_128": _tool_response("wrong_name", "{}"),
        "response_format:bogus_schema_negative": ProbeResponse(ok=True, http_status=200)})
    result = asyncio.run(KimiKVVCheck().run(_context(client, "kimi-k3")))
    assert result.metrics["verdict"] == "failed"
    assert result.metrics["hard_failed"] == 2
    assert len(result.findings) == 2


def test_kimi_raw_body_serializes_message_tools_and_malformed_history_without_shared_changes():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body["messages"][0]["role"] == "system":
            assert "tools" not in body
            assert body["messages"][0]["tools"][0]["function"]["name"] == "get_weather"
            return httpx.Response(200, json=_tool_response("get_weather", '{"city":"Beijing"}').raw_response)
        if body["tool_choice"] == "auto":
            assert body["messages"][1]["tool_calls"][0]["function"] == {"arguments": "{}"}
            assert body["messages"][2]["role"] == "tool"
        return httpx.Response(400, json={"error": {"message": "invalid tool request"}})

    async def run():
        context = _context(None, "kimi-k3")
        client = ProbeClient(context.spec)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as session:
            client._client = session
            context.client = client
            check = KimiKVVCheck()
            dynamic = await check._dynamic_tools(context, asyncio.Semaphore(4))
            rejected = await check._toolcall_reject(context, asyncio.Semaphore(4))
            return dynamic, rejected

    dynamic, rejected = asyncio.run(run())
    assert dynamic["verdict"] == rejected["verdict"] == "verified"
    assert len(bodies) == 4
    assert all(body["max_tokens"] <= 96 and "temperature" not in body for body in bodies)
