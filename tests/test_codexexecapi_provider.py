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
        provider._resolve_provider_url()

    monkeypatch.setenv("CODEX_EXEC_API_URL", "http://cliproxy.invalid:8317")
    assert provider._resolve_provider_url() == "http://cliproxy.invalid:8317/v1/responses"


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


def test_codexexecapi_still_refuses_a_model_it_does_not_list() -> None:
    with pytest.raises(RuntimeError, match="is not supported"):
        provider.build_payload("Research this topic", {"model": "gpt-4o"})


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini"])
def test_codexexecapi_refuses_models_the_proxy_cannot_ground_or_does_not_serve(model: str) -> None:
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
