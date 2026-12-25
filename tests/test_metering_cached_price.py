"""Text a provider reads from its cache is charged at the model's cached price."""
from pathlib import Path

import pytest

import FilePromptForge

PRICE = {"input_price_per_million_usd": 2.0, "output_price_per_million_usd": 10.0}
CACHED = {"raw_pricing": {"input_cache_read": "0.0000002"}}  # $0.20 per million
LONG = {**CACHED, "pricing_tiers": [{
    "minimum_input_tokens": 500_000, "input_price_per_million_usd": 4.0,
    "output_price_per_million_usd": 20.0, "cached_input_price_per_million_usd": 0.4,
}]}

GPT = {"usage": {"input_tokens": 100_000, "output_tokens": 1000, "input_tokens_details": {"cached_tokens": 80_000}}}
CLAUDE = {"usage": {"input_tokens": 5000, "output_tokens": 1000, "cache_read_input_tokens": 80_000, "cache_creation_input_tokens": 15_000}}
GEMINI = {"usageMetadata": {"promptTokenCount": 100_000, "candidatesTokenCount": 1000, "cachedContentTokenCount": 80_000}}


def _cost(monkeypatch, provider: str, model: str, response: dict, metadata: dict) -> dict:
    monkeypatch.syspath_prepend(str(Path(list(FilePromptForge.__path__)[0]).resolve()))
    from metering.event_builder import MeteringEventBuilder

    builder = MeteringEventBuilder(provider=provider, model=model, run_id="run-1")
    builder._pricing_data = [{"model": f"{provider}/{model}", **PRICE, "metadata": metadata}]
    return builder.build_event(response=response, latency_ms=1)["cost"]


@pytest.mark.parametrize(("provider", "model", "response"), [
    ("openai", "gpt-6-luna", GPT),
    ("codexexecapi", "gpt-6-luna", GPT),
    ("anthropic", "claude-haiku-5-5", CLAUDE),
    ("codexexecapi", "claude-haiku-5-5", CLAUDE),
    ("google", "gemini-4-hydrogen", GEMINI),
])
def test_cached_text_has_the_cached_price(monkeypatch, provider: str, model: str, response: dict) -> None:
    # Each answer is 100,000 tokens in, 80,000 of them from the cache.
    cost = _cost(monkeypatch, provider, model, response, CACHED)

    assert float(cost["input_tokens_cost"]) == pytest.approx(0.04)
    assert float(cost["cached_input_cost"]) == pytest.approx(0.016)
    assert float(cost["output_tokens_cost"]) == pytest.approx(0.01)
    assert float(cost["model_tokens"]) == float(cost["total"]) == pytest.approx(0.066)
    assert "cached_tokens_priced_at_discount:80000" in cost["notes"]


@pytest.mark.parametrize("response", [GPT, GEMINI])
def test_a_model_without_a_cached_price_charges_all_input_once(monkeypatch, response: dict) -> None:
    provider = "google" if response is GEMINI else "openai"
    cost = _cost(monkeypatch, provider, "some-model", response, {})

    assert float(cost["total"]) == pytest.approx(0.21)
    assert float(cost["cached_input_cost"]) == 0
    assert "cached_tokens_priced_as_input:80000" in cost["notes"]


def test_a_long_prompt_uses_that_tiers_cached_price(monkeypatch) -> None:
    long = {"usage": {"input_tokens": 600_000, "output_tokens": 1000, "input_tokens_details": {"cached_tokens": 500_000}}}

    assert float(_cost(monkeypatch, "openai", "gpt-6-luna", long, LONG)["total"]) == pytest.approx(0.4 + 0.2 + 0.02)


def test_a_price_stated_by_the_provider_stays_as_it_is(monkeypatch) -> None:
    answer = {"usage": {"prompt_tokens": 100_000, "completion_tokens": 1000, "total_tokens": 101_000, "cost": 0.05,
                        "prompt_tokens_details": {"cached_tokens": 80_000}}}

    assert float(_cost(monkeypatch, "openrouter", "some-model", answer, CACHED)["total"]) == pytest.approx(0.05)


# Haiku's prices: writing to the cache costs 1.25 times the input price for 5 minutes and twice for an hour.
WRITES = {
    **CACHED, "cache_write_5m_price_per_million_usd": 2.5, "cache_write_1h_price_per_million_usd": 4.0,
    "pricing_tiers": [{
        "minimum_input_tokens": 100_001, "input_price_per_million_usd": 10.0, "output_price_per_million_usd": 50.0,
        "cached_input_price_per_million_usd": 1.0, "cache_write_5m_price_per_million_usd": 12.5,
        "cache_write_1h_price_per_million_usd": 20.0,
    }],
}


@pytest.mark.parametrize(("durations", "expected"), [
    ({}, 0.01 + 0.0375),  # Without a duration it is Anthropic's default, 5 minutes.
    ({"ephemeral_5m_input_tokens": 15_000, "ephemeral_1h_input_tokens": 0}, 0.01 + 0.0375),
    ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 15_000}, 0.01 + 0.06),
    ({"ephemeral_5m_input_tokens": 5_000, "ephemeral_1h_input_tokens": 10_000}, 0.01 + 0.0125 + 0.04),
])
def test_text_written_to_the_cache_has_its_own_price(monkeypatch, durations: dict, expected: float) -> None:
    answer = {"usage": {**CLAUDE["usage"], "cache_creation": durations}}
    cost = _cost(monkeypatch, "codexexecapi", "claude-haiku-5-5", answer, WRITES)

    assert float(cost["input_tokens_cost"]) == pytest.approx(expected)
    assert float(cost["total"]) == pytest.approx(expected + 0.016 + 0.01)


def test_openrouters_names_for_the_write_prices_are_read_too(monkeypatch) -> None:
    prices = {"raw_pricing": {**CACHED["raw_pricing"], "input_cache_write": "0.0000025", "input_cache_write_1h": "0.000004"}}
    answer = {"usage": {**CLAUDE["usage"], "cache_creation": {"ephemeral_1h_input_tokens": 15_000}}}

    assert float(_cost(monkeypatch, "anthropic", "claude-opus-5", answer, prices)["input_tokens_cost"]) == pytest.approx(0.07)


def test_a_long_prompt_uses_that_tiers_write_price(monkeypatch) -> None:
    answer = {"usage": {"input_tokens": 1000, "output_tokens": 1000, "cache_read_input_tokens": 100_000,
                        "cache_creation_input_tokens": 50_000, "cache_creation": {"ephemeral_1h_input_tokens": 50_000}}}

    assert float(_cost(monkeypatch, "codexexecapi", "claude-haiku-5-5", answer, WRITES)["total"]) == pytest.approx(
        0.01 + 0.1 + 1.0 + 0.05)


def test_an_answer_in_parts_is_priced_part_by_part(monkeypatch) -> None:
    """Claude paused twice. No part is a long prompt except the last, though their sum always was."""
    monkeypatch.syspath_prepend(str(Path(list(FilePromptForge.__path__)[0]).resolve()))
    from providers.anthropic.fpf_anthropic_main import complete_answer

    def part(stop: str, read: int, written: int) -> dict:
        return {"stop_reason": stop, "content": [{"type": "server_tool_use"}, {"type": "text", "text": "Found."}],
                "usage": {"input_tokens": 1000, "output_tokens": 1000, "cache_read_input_tokens": read,
                          "cache_creation_input_tokens": written, "cache_creation": {"ephemeral_1h_input_tokens": written}}}

    parts = [part("pause_turn", 0, 60_000), part("pause_turn", 60_000, 30_000), part("end_turn", 90_000, 20_000)]
    answer = complete_answer(lambda request: parts.pop(0), {"messages": [], "max_tokens": 5000})

    assert answer["usage"]["model_calls"] == [
        [61_000, 0, 1000, 0, 60_000], [91_000, 60_000, 1000, 0, 30_000], [111_000, 90_000, 1000, 0, 20_000]]
    short = 2 * 0.002 + 0.012 + 0.24 + 0.12 + 2 * 0.01  # input, read, written twice, output
    long = 0.01 + 0.09 + 0.4 + 0.05
    assert float(_cost(monkeypatch, "codexexecapi", "claude-haiku-5-5", answer, WRITES)["total"]) == pytest.approx(short + long)
