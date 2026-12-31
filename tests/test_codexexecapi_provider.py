import json

import pytest

from FilePromptForge.providers.codexexecapi import fpf_codexexecapi_main as provider


@pytest.mark.parametrize("model", ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"])
def test_codexexecapi_supports_gpt_56_family(model: str) -> None:
    payload, files = provider.build_payload(
        "Research this topic",
        {"model": model, "reasoning_effort": "high"},
    )

    assert files is None
    assert payload["model"] == model
    assert payload["reasoning"] == {"effort": "high"}


def test_codexexecapi_defaults_reasoning_to_medium() -> None:
    payload, _ = provider.build_payload("Research this topic", {"model": "gpt-5.6-luna"})

    assert payload["reasoning"] == {"effort": "medium"}


def test_codexexecapi_address_comes_only_from_the_environment(monkeypatch) -> None:
    from FilePromptForge.providers.codexexecapi import fpf_codexexecapi_main as provider
    import pytest

    monkeypatch.delenv("CODEX_EXEC_API_URL", raising=False)
    with pytest.raises(RuntimeError, match="CODEX_EXEC_API_URL is required"):
        provider._resolve_provider_url("gpt-6-luna")

    monkeypatch.setenv("CODEX_EXEC_API_URL", "http://cliproxy.invalid:8317")
    assert provider._resolve_provider_url("gpt-6-luna") == "http://cliproxy.invalid:8317/v1/responses"
    assert provider._resolve_provider_url("claude-haiku-5-5") == "http://cliproxy.invalid:8317/v1/messages"
    assert provider._resolve_provider_url("grok-4.7-high") == "http://cliproxy.invalid:8317/v1/chat/completions"


def test_codexexecapi_token_comes_only_from_the_authorization_header(monkeypatch) -> None:
    import pytest

    monkeypatch.setenv("CODEX_EXEC_API_TOKEN", "from-environment")
    monkeypatch.setenv("CODEXEXECAPI_API_KEY", "from-environment")
    with pytest.raises(RuntimeError, match="Authorization: Bearer"):
        provider._extract_bearer_token({})
    assert provider._extract_bearer_token({"Authorization": "Bearer from-header"}) == "from-header"


@pytest.mark.parametrize("model", ["gpt-6-luna"])
def test_codexexecapi_supports_the_models_cliproxy_serves(model: str) -> None:
    payload, _ = provider.build_payload("Research this topic", {"model": f"codexexecapi:{model}"})

    assert payload["model"] == model


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.3-astra"])
def test_gpt_high_has_a_distinct_standard_proxy_request(monkeypatch, model) -> None:
    monkeypatch.setenv("CODEX_EXEC_API_URL", "http://cliproxy.invalid:8317")
    payload, files = provider.build_payload(
        "Research this topic",
        {"model": f"codexexecapi:{model}", "reasoning_effort": "high"},
    )
    assert files is None
    assert payload["model"] == model
    assert payload["service_tier"] == "default"
    assert payload["reasoning"] == {"effort": "high"}
    assert payload["tools"] == [{"type": "web_search"}]
    assert provider._resolve_provider_url(payload["model"]) == "http://cliproxy.invalid:8317/v1/responses"
    with pytest.raises(RuntimeError, match="not supported"):
        provider.build_payload("Research this topic", {"model": f"openai:{model}"})


@pytest.mark.parametrize(("level", "cap"), [("low", 16000), ("medium", 16000), ("high", 120000)])
def test_helium_honours_the_website_completion_limit_and_requires_search(level, cap):
    prompt = "Review the supplied brief."
    payload, _ = provider.build_payload(
        prompt, {"model": "codexexecapi:gemini-helium-" + level, "max_completion_tokens": cap, "max_tokens": 123},
    )
    assert payload["generationConfig"]["maxOutputTokens"] == cap
    assert payload["tools"] == [{"googleSearch": {}}]
    assert "Google Search" in payload["systemInstruction"]["parts"][0]["text"]
    assert payload["contents"][0]["parts"][0]["text"] == prompt


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_helium_subscription_evidence_and_cost(monkeypatch, level):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(provider.__file__).resolve().parents[2]))
    from metering.event_builder import MeteringEventBuilder
    model = "gemini-helium-" + level
    monkeypatch.setenv("CODEX_EXEC_API_URL", "http://cliproxy.invalid:8317/v1")
    payload, _ = provider.build_payload("Use Google Search", {"model": model, "max_tokens": 120000})
    assert payload["generationConfig"]["maxOutputTokens"] == 120000
    assert provider._resolve_provider_url(model) == f"http://cliproxy.invalid:8317/v1beta/models/{model}:generateContent"
    result = {
        "modelVersion": "gemini-4-helium",
        "candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"thought": True, "text": "excluded"}, {"text": "first "}, {"text": "second"}]},
            "groundingMetadata": {"webSearchQueries": ["query"], "groundingChunks": [{"web": {"uri": "https://example.org"}}]},
        }],
        "usageMetadata": {"promptTokenCount": 250, "candidatesTokenCount": 92, "thoughtsTokenCount": 718, "totalTokenCount": 1060},
    }

    def post(body):
        assert "model" not in body and body["tools"] == [{"googleSearch": {}}]
        return result

    answer = provider._helium_answer(post, payload)
    assert provider.parse_response(answer) == "first second"
    assert "718" in provider.extract_reasoning(answer)
    builder = MeteringEventBuilder(provider="codexexecapi", model=model, run_id="run-1")
    builder._pricing_data = [{"model": f"codexexecapi/{model}", "input_price_per_million_usd": 1.5,
                              "output_price_per_million_usd": 7.5, "metadata": {}}]
    event = builder.build_event(response=answer, latency_ms=12)
    assert event["provider"] == "codexexecapi" and event["model"] == model
    assert event["tools"]["web_search"]["query_count"] == 1
    assert float(event["cost"]["tools"]) == 0
    assert float(event["cost"]["total"]) == pytest.approx(0.00645)
    result["candidates"][0]["finishReason"] = "MAX_TOKENS"
    with pytest.raises(RuntimeError, match="did not complete"):
        provider._helium_answer(post, payload)
    result["candidates"][0].update(finishReason="STOP", groundingMetadata={})
    with pytest.raises(RuntimeError, match="no Google Search"):
        provider._helium_answer(post, payload)


def test_codexexecapi_still_refuses_a_model_it_does_not_list() -> None:
    with pytest.raises(RuntimeError, match="is not supported"):
        provider.build_payload("Research this topic", {"model": "gpt-4o"})


@pytest.mark.parametrize("model", ["claude-opus-5-5", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini"])
def test_codexexecapi_refuses_models_that_are_not_offered_through_the_proxy(model: str) -> None:
    with pytest.raises(RuntimeError, match="is not supported"):
        provider.build_payload("Research this topic", {"model": model})


def _luna_answer() -> dict:
    return {
        "id": "resp_1",
        "object": "response",
        "status": "completed",
        "model": "gpt-6-luna",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "Looking."}]},
            {"type": "web_search_call", "action": {"type": "search", "queries": ["tritium price", "tritium supply"]}},
            {"type": "web_search_call", "action": {"type": "open_page", "url": "https://example.org"}},
            {"type": "message", "content": [{"type": "output_text", "text": "First part."}]},
            {"type": "message", "content": [{"type": "output_text", "text": "Second part."}]},
        ],
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 200,
            "total_tokens": 1200,
            "output_tokens_details": {"reasoning_tokens": 50},
        },
    }


def test_codexexecapi_reads_the_answer_without_the_progress_notes() -> None:
    response = provider._read_response(_luna_answer())

    assert provider.parse_response(response) == "First part.\n\nSecond part."
    assert provider.extract_reasoning(response).endswith("reasoning_output_tokens=50")


def test_codexexecapi_refuses_an_empty_answer() -> None:
    with pytest.raises(RuntimeError, match="no answer text"):
        provider._read_response({"status": "incomplete", "output": []})


def test_codexexecapi_searches_are_counted_at_no_charge(monkeypatch) -> None:
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(provider.__file__).resolve().parents[2]))
    from metering.event_builder import MeteringEventBuilder

    builder = MeteringEventBuilder(provider="codexexecapi", model="gpt-6-luna", run_id="run-1")
    event = builder.build_event(response=provider._read_response(_luna_answer()), latency_ms=1)

    assert event["tools"]["web_search"]["query_count"] == 2
    assert event["tools"]["web_search"]["tool_call_count"] == 2
    assert float(event["cost"]["tools"]) == 0.0
    assert "tool_cost_unknown" not in event["cost"]["notes"]


def _grok_answer(calls: list[list[int]] | None = None) -> dict:
    return {
        "id": "chatcmpl-1",
        "model": "grok-4.7-high",
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "A cited report."}}],
        "usage": {
            "prompt_tokens": 250_000,
            "completion_tokens": 1000,
            "total_tokens": 251_000,
            "prompt_tokens_details": {"cached_tokens": 200_000},
            "completion_tokens_details": {"reasoning_tokens": 400},
            "model_calls": calls or [[30_000, 20_000, 100], [220_000, 180_000, 900]],
        },
        "web_search_calls": [
            {"type": "web_search_call", "status": "completed", "action": {"type": "search", "query": "tritium", "sources": []}},
            {"type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": "https://example.org"}},
        ],
    }


def test_grok_is_asked_to_search_through_the_chat_address() -> None:
    payload, _ = provider.build_payload("Research this", {"model": "codexexecapi:grok-4.7-high", "reasoning_effort": "low"})

    assert payload == {
        "model": "grok-4.7-high",
        "messages": [{"role": "user", "content": "Research this"}],
        "tools": [{"type": "web_search"}],
        "stream": False,
    }


@pytest.mark.parametrize(("calls", "long_call"), [
    ([[100_000, 80_000, 100], [150_000, 120_000, 900]], (0, 0, 0)),
    ([[30_000, 20_000, 100], [220_000, 180_000, 900]], (220_000, 180_000, 900)),
])
def test_grok_searches_reasoning_and_price_are_read_from_its_answer(monkeypatch, calls, long_call) -> None:
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(provider.__file__).resolve().parents[2]))
    from metering.event_builder import MeteringEventBuilder

    response = provider._read_response(provider._from_chat(_grok_answer(calls)))
    assert provider.parse_response(response) == "A cited report."
    assert provider.extract_reasoning(response).endswith("reasoning_output_tokens=400")

    builder = MeteringEventBuilder(provider="codexexecapi", model="grok-4.7-high", run_id="run-1")
    builder._pricing_data = [{
        "model": "codexexecapi/grok-4.7-high",
        "input_price_per_million_usd": 2.0,
        "output_price_per_million_usd": 6.0,
        "metadata": {"raw_pricing": {"input_cache_read": "0.0000005"}, "pricing_tiers": [
            {"minimum_input_tokens": 200_000, "input_price_per_million_usd": 4.0,
             "output_price_per_million_usd": 12.0, "cached_input_price_per_million_usd": 1.0},
        ]},
    }]
    event = builder.build_event(response=response, latency_ms=1)
    assert event["tools"]["web_search"]["query_count"] == 1
    assert event["tools"]["web_search"]["open_page_count"] == 1
    # The answer sums two calls, 250,000 prompt tokens of which 200,000 came from the cache at a quarter of
    # the price. The double long-prompt price goes by the call: the sum alone never sets it.
    prompt, cached, output = long_call
    base = 0.05 * 2.0 + 0.2 * 0.5 + 0.001 * 6.0
    doubled = ((prompt - cached) * 2.0 + cached * 0.5 + output * 6.0) / 1_000_000
    assert float(event["cost"]["total"]) == pytest.approx(base + doubled)


def _search(url: str = "https://www.example.org/a") -> list[dict]:
    return [
        {"type": "server_tool_use", "name": "web_search", "input": {"query": "tritium"}},
        {"type": "web_search_tool_result", "content": [{"type": "web_search_result", "url": url}]},
    ]


def _cited(text: str, *urls: str) -> dict:
    return {
        "type": "text",
        "text": text,
        "citations": [{"type": "web_search_result_location", "url": url, "title": "A page"} for url in urls],
    }


def _haiku_answer() -> dict:
    return {
        "type": "message",
        "model": "claude-haiku-5-5",
        "stop_reason": "end_turn",
        "content": [
            {"type": "thinking", "thinking": "I should search."},
            {"type": "text", "text": "Let me look."},
            *_search(),
            {"type": "thinking", "thinking": "Enough."},
            {"type": "text", "text": "# Tritium\n\nStocks are "},
            _cited("about 25 kg", "https://www.example.org/a", "https://b.org/x_(y)"),
            {"type": "text", "text": ", mostly in Canada."},
        ],
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 300,
            "cache_read_input_tokens": 90,
            "output_tokens": 50,
            "server_tool_use": {"web_search_requests": 1},
        },
    }


class _Reply:
    def __init__(self, answer: dict) -> None:
        self.answer = answer

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.answer).encode("utf-8")


class _Checks:
    def assert_grounding_and_reasoning(self, answer: dict, provider) -> None:
        assert provider.extract_reasoning(answer)


def _run_claude(monkeypatch, *answers: dict, cfg: dict | None = None) -> tuple[dict, list[dict]]:
    sent: list[dict] = []
    waiting = list(answers)

    def urlopen(request, **_kwargs):
        sent.append({"url": request.full_url, "headers": dict(request.header_items()), **json.loads(request.data)})
        return _Reply(waiting.pop(0))

    monkeypatch.setenv("CODEX_EXEC_API_URL", "http://cliproxy.invalid:8317")
    monkeypatch.setattr(provider.urllib.request, "urlopen", urlopen)
    payload, headers = provider.build_payload(
        "Research this topic",
        {"model": "claude-haiku-5-5", "max_completion_tokens": 50000, "reasoning": {"effort": "high"}, **(cfg or {})},
    )
    answer = provider.execute_and_verify(
        "", payload, {**(headers or {}), "Authorization": "Bearer token"}, _Checks(), timeout=5
    )
    return answer, sent


def test_opus_report_searches_opens_pages_and_keeps_its_effort(monkeypatch) -> None:
    response = {**_haiku_answer(), "model": "claude-opus-5-6"}
    _, (sent,) = _run_claude(monkeypatch, response, cfg={
        "model": "codexexecapi:claude-opus-5-6", "max_tokens": 120000, "temperature": 0.4, "reasoning": {"effort": "high"},
    })
    assert sent["url"] == "http://cliproxy.invalid:8317/v1/messages"
    assert sent["model"] == "claude-opus-5-6"
    assert sent["output_config"] == {"effort": "high"}
    assert sent["thinking"]["type"] == "adaptive" and sent["tool_choice"] == {"type": "auto"}
    assert [tool["name"] for tool in sent["tools"]] == ["web_search", "web_fetch"]
    assert "temperature" not in sent


def test_sonnet_judgment_uses_proxy_messages(monkeypatch) -> None:
    response = {**_haiku_answer(), "model": "claude-sonnet-5-5"}
    answer, (sent,) = _run_claude(monkeypatch, response, cfg={"model": "codexexecapi:claude-sonnet-5-5", "json": True})
    assert sent["url"] == "http://cliproxy.invalid:8317/v1/messages"
    assert sent["model"] == "claude-sonnet-5-5"
    assert "service_tier" not in sent
    assert provider.parse_response(answer)


def test_claude_uses_the_proxys_messages_address_with_search_and_thinking(monkeypatch) -> None:
    answer, (request,) = _run_claude(monkeypatch, _haiku_answer())

    assert request["url"] == "http://cliproxy.invalid:8317/v1/messages"
    assert request["headers"]["Authorization"] == "Bearer token"
    assert request["headers"]["Anthropic-version"] == "2023-06-01"
    assert request["max_tokens"] == 128000  # The answer's limit and room to think, up to Claude's own
    assert request["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert request["output_config"] == {"effort": "high"}
    assert [tool["name"] for tool in request["tools"]] == ["web_search", "web_fetch"]
    assert request["tools"][1]["max_uses"] == 20
    assert "link its web address" in request["system"]
    assert "service_tier" not in request
    assert provider.extract_reasoning(answer) == "I should search.\n\nEnough."


def test_a_light_claude_report_opens_fewer_pages(monkeypatch) -> None:
    _, (light,) = _run_claude(monkeypatch, _haiku_answer(), cfg={"reasoning": {"effort": "medium"}})
    assert light["tools"][1]["max_uses"] == 16
    assert provider.build_payload("Judge", {"model": "claude-haiku-5-5", "max_tokens": 4000, "json": True})[0]["tools"][1:] == []


def test_claude_gets_an_address_for_each_doi_the_request_names(monkeypatch) -> None:
    def lookup(request, **_kwargs):
        if "ada2ab" in request.full_url:
            raise OSError("no answer")
        doi = request.full_url.removeprefix("https://doi.org/api/handles/").removesuffix("?type=URL")
        return _Reply({"values": [{"type": "URL", "data": {"value": f"https://iopscience.iop.org/article/{doi}"}}]})

    monkeypatch.setattr(provider.urllib.request, "urlopen", lookup)
    brief = (
        "Meschini et al., DOI 10.1088/1741-4326/acf3fc. BABY, DOIs 10.1088/1741-4326/ada2ab and "
        "10.1088/1741-4326/ae6f31. Again: 10.1088/1741-4326/acf3fc; Clark (https://doi.org/10.1017/S002237782500039X)."
    )
    cfg = {"model": "claude-haiku-5-5", "max_tokens": 4000}
    request, links = provider.build_payload(brief, cfg)[0]["messages"][0]["content"]
    assert request["text"] == brief
    assert links["text"].splitlines()[1:] == [
        "https://iopscience.iop.org/article/10.1088/1741-4326/acf3fc",
        "https://doi.org/10.1088/1741-4326/ada2ab",
        "https://iopscience.iop.org/article/10.1088/1741-4326/ae6f31",
    ]
    assert len(provider.build_payload("No papers", cfg)[0]["messages"][0]["content"]) == 1
    assert len(provider.build_payload(brief, {**cfg, "json": True})[0]["messages"][0]["content"]) == 1


def test_claude_sentences_stay_whole_and_show_their_sources() -> None:
    assert provider.parse_response(_haiku_answer()) == (
        "# Tritium\n\nStocks are about 25 kg ([example.org](https://www.example.org/a); "
        "[b.org](https://b.org/x_%28y%29)), mostly in Canada."
    )


def test_claudes_own_link_is_not_repeated() -> None:
    answer = _haiku_answer()
    answer["content"] = [
        *_search(),
        {"type": "text", "text": "One GW burns 56 kg a year."},
        _cited("A 3 GW plant burns 170 kg.", "https://a.org/x"),
        {"type": "text", "text": " ([A review](https://a.org/x)). Next."},
    ]

    assert provider.parse_response(answer) == (
        "One GW burns 56 kg a year. A 3 GW plant burns 170 kg. ([A review](https://a.org/x)). Next."
    )


def test_claude_json_answers_get_no_links() -> None:
    answer = _haiku_answer()
    answer["content"] = [*_search(), {"type": "text", "text": '{"reason": "'}, _cited("25 kg", "https://a.org"), {"type": "text", "text": '"}'}]

    assert json.loads(provider.parse_response(answer)) == {"reason": "25 kg"}


def test_claude_keeps_a_report_that_was_written_before_its_last_search() -> None:
    answer = _haiku_answer()
    answer["content"] = [{"type": "text", "text": "The whole report. " * 5}, *_search(), {"type": "text", "text": "Checked."}]

    assert provider.parse_response(answer) == ("The whole report. " * 5) + "\n\nChecked."


def test_claude_goes_on_after_a_pause(monkeypatch) -> None:
    paused = {**_haiku_answer(), "stop_reason": "pause_turn", "content": _haiku_answer()["content"][:4]}
    answer, requests = _run_claude(monkeypatch, paused, _haiku_answer())

    assert len(requests) == 2
    assert requests[1]["messages"][1] == {"role": "assistant", "content": paused["content"]}
    assert answer["stop_reason"] == "end_turn"
    assert answer["usage"]["server_tool_use"]["web_search_requests"] == 2
    assert answer["usage"]["output_tokens"] == 100
    assert provider.parse_response(answer).startswith("# Tritium")


def test_claude_that_answered_without_a_search_is_asked_for_one_once(monkeypatch) -> None:
    thought = {"type": "thinking", "thinking": "I know this.", "signature": "s"}
    from_memory = {**_haiku_answer(), "content": [thought, {"type": "text", "text": '{"score": 1}'}]}
    checked = {**_haiku_answer(), "content": [*_search(), {"type": "text", "text": '{"score": 4}'}]}
    answer, requests = _run_claude(monkeypatch, from_memory, checked, cfg={"json": True})

    assert len(requests) == 2
    assert "Search the web before you answer" in requests[0]["system"]
    assert requests[1]["messages"][:-1] == [*requests[0]["messages"], {"role": "assistant", "content": from_memory["content"]}]
    assert "Search the web now" in requests[1]["messages"][-1]["content"]
    assert provider.parse_response(answer) == '{"score": 4}'
    assert answer["content"][0] == thought
    assert answer["usage"]["output_tokens"] == 100

    answer, requests = _run_claude(monkeypatch, from_memory, from_memory)
    assert len(requests) == 2  # Still no search: FPF's own check then refuses the answer.


@pytest.mark.parametrize(
    ("change", "message"),
    [({"stop_reason": "refusal"}, "declined"), ({"content": []}, "no answer text")],
)
def test_claude_answers_without_a_report_fail_with_the_reason(monkeypatch, change: dict, message: str) -> None:
    with pytest.raises(RuntimeError, match=message):
        _run_claude(monkeypatch, {**_haiku_answer(), **change})


def test_pages_claude_opened_are_counted_without_a_charge(monkeypatch) -> None:
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(provider.__file__).resolve().parents[2]))
    from grounding_enforcer import detect_grounding
    from metering.event_builder import MeteringEventBuilder

    answer = _haiku_answer()
    answer["usage"]["server_tool_use"] = {"web_search_requests": 0, "web_fetch_requests": 3}
    event = MeteringEventBuilder(provider="codexexecapi", model="claude-haiku-5-5", run_id="run-1").build_event(
        response=answer, latency_ms=1
    )

    assert event["tools"]["web_search"]["open_page_count"] == 3
    assert float(event["cost"]["tools"]) == 0.0
    assert detect_grounding({"usage": answer["usage"], "content": []}, "codexexecapi")


def test_claude_gets_room_to_think_up_to_its_own_limit() -> None:
    def limit(model: str, tokens: int) -> int:
        return provider.build_payload("Judge this", {"model": model, "max_completion_tokens": tokens})[0]["max_tokens"]

    assert [limit("claude-haiku-5-5", tokens) for tokens in (4000, 16000, 120000)] == [116000, 128000, 128000]


def test_claude_cut_off_while_thinking_writes_from_its_research(monkeypatch) -> None:
    notes = {"type": "text", "text": "I'll try both sources before writing."}
    cut_off = {**_haiku_answer(), "stop_reason": "max_tokens"}
    thinking = {**cut_off, "content": [notes, *_search(), {"type": "thinking", "thinking": "Next"}]}
    report = {**_haiku_answer(), "content": [{"type": "text", "text": "# The report, longer than the notes before it"}]}

    answer, requests = _run_claude(monkeypatch, thinking, report)
    assert provider.parse_response(answer) == "# The report, longer than the notes before it"
    assert [message["role"] for message in requests[1]["messages"]] == ["user", "assistant", "user"]
    assert requests[1]["messages"][1]["content"] == [notes, *_search()]  # Without the cut-off thought
    assert requests[1]["tool_choice"] == {"type": "none"}
    assert requests[1]["tools"] == requests[0]["tools"]
    assert answer["usage"]["output_tokens"] == 100

    # It is asked once, and only when there is research to write from.
    with pytest.raises(RuntimeError, match="before writing its answer"):
        _run_claude(monkeypatch, thinking, thinking)
    with pytest.raises(RuntimeError, match="no answer text"):
        _run_claude(monkeypatch, {**cut_off, "content": [{"type": "thinking", "thinking": "Hm"}]})

    # A report it had hardly begun is written again.
    answer, requests = _run_claude(monkeypatch, cut_off, report)
    assert provider.parse_response(answer).startswith("# The report")
    assert requests[1]["messages"][1]["content"][-1]["type"] == "web_search_tool_result"


def test_claude_goes_on_with_a_report_that_was_cut_off(monkeypatch) -> None:
    written = "# Tritium\n\n" + "Stocks are small. " * 300 + "\n\n| Case | kg |\n|---|---|\n| Base | 1.14 |\n"
    cut_off = {
        **_haiku_answer(),
        "stop_reason": "max_tokens",
        "content": [*_search(), {"type": "text", "text": written + "| Stress ("}, _cited("5.4", "https://b.org"), {"type": "text", "text": " kg"}],
    }
    rest = {
        **_haiku_answer(),
        "content": [{"type": "thinking", "thinking": "On with the table."}, {"type": "text", "text": "| Stress | 5.4 |\n\nDone."}],
    }

    answer, requests = _run_claude(monkeypatch, cut_off, rest)
    assert provider.parse_response(answer) == written + "| Stress | 5.4 |\n\nDone."
    beginning, go_on = requests[1]["messages"][1:]
    assert beginning["content"] == [*_search(), {"type": "text", "text": written}]  # Without the unfinished line
    assert go_on["content"].endswith("The last line that arrived is:\n| Base | 1.14 |")
    assert requests[1]["tool_choice"] == {"type": "none"}
    assert answer["usage"]["output_tokens"] == 100

    # It is asked once; what there is by then is given back.
    answer, requests = _run_claude(monkeypatch, cut_off, {**rest, "stop_reason": "max_tokens"})
    assert len(requests) == 2 and provider.parse_response(answer).endswith("Done.")


def test_claude_through_the_proxy_is_counted_in_claudes_shape(monkeypatch) -> None:
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(provider.__file__).resolve().parents[2]))
    from metering.event_builder import MeteringEventBuilder

    builder = MeteringEventBuilder(provider="codexexecapi", model="claude-haiku-5-5", run_id="run-1")
    event = builder.build_event(response=_haiku_answer(), latency_ms=1)

    assert event["provider"] == "codexexecapi"
    assert event["tools"]["web_search"]["query_count"] == 1
    assert float(event["cost"]["tools"]) == 0.0
    assert "tool_cost_unknown" not in event["cost"]["notes"]
    assert builder._calculate_billable_token_buckets(builder._extract_metering(_haiku_answer())["tokens"])[
        "billable_input_tokens"
    ] == 400
