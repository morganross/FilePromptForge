import pytest

from FilePromptForge.metering import GeminiMeteringExtractor
from FilePromptForge.providers.google.fpf_google_main import build_payload


def test_gemini_3_preserves_medium_thinking_level() -> None:
    payload, headers = build_payload(
        "research this",
        {
            "model": "gemini-3.7-flash",
            "reasoning": {"effort": "medium"},
        },
    )

    assert headers is None
    assert payload["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "medium",
        "includeThoughts": True,
    }


def test_gemini_4_leaves_out_sampling_and_limits_output() -> None:
    payload, _ = build_payload(
        "research this",
        {
            "model": "gemini-4-carbon",
            "max_completion_tokens": 128000,
            "temperature": 0.4,
            "top_p": 0.9,
        },
    )

    # With no level set, Google uses the model's own default.
    assert payload["generationConfig"] == {
        "maxOutputTokens": 65536,
        "thinkingConfig": {"includeThoughts": True},
    }
    assert payload["tools"] == [{"google_search": {}}]


@pytest.mark.parametrize(
    "model, effort",
    [
        ("gemini-4-carbon", "medium"),
        ("gemini-4-argon", "high"),
        ("gemini-4-neon", "xhigh"),
        ("gemini-4-hydrogen", "xhigh"),
    ],
)
def test_gemini_4_sends_the_levels_each_model_accepts(model: str, effort: str) -> None:
    payload, _ = build_payload("research this", {"model": model, "reasoning": {"effort": effort}})

    assert payload["generationConfig"]["thinkingConfig"]["thinkingLevel"] == effort


@pytest.mark.parametrize(
    "model, effort",
    [
        ("gemini-4-carbon", "xhigh"),
        ("gemini-4-argon", "xhigh"),
        ("gemini-4-neon", "minimal"),
        ("gemini-4-hydrogen", "none"),
    ],
)
def test_gemini_4_refuses_levels_the_model_rejects(model: str, effort: str) -> None:
    with pytest.raises(RuntimeError, match="Unsupported reasoning effort"):
        build_payload("research this", {"model": model, "reasoning": {"effort": effort}})


def test_gemini_4_search_is_billed_per_query() -> None:
    assert GeminiMeteringExtractor({}, model="gemini-4-carbon")._get_billing_unit() == "per_query"
