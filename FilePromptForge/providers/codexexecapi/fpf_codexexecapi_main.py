"""
CodexExecAPI provider adapter for FPF.

This provider sends its requests to the private CLIProxyAPI instead of the public
OpenAI and Anthropic APIs. GPT models use the proxy's Responses address and Claude
models its Messages address: each answers with every web search listed, so FPF can
count them. (The proxy's Responses address drops Claude's searches.) Grok runs on a
Cursor plan behind the proxy and uses its chat address, the only one that keeps the
list of searches our Cursor connector adds to the answer.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple
import json
import logging
import os
import random
import sys
import time
import urllib.error
import urllib.request

from ..anthropic import fpf_anthropic_main as claude

LOG = logging.getLogger("fpf_codexexecapi_main")

REQUIRES_GROUNDING = True
REQUIRES_REASONING = True
HELIUM_MODELS = {"gemini-helium-low", "gemini-helium-medium", "gemini-helium-high"}
# The models the live CLIProxyAPI serves and that pass FPF's grounding and reasoning checks
# through it. gpt-5.5, gpt-5.4 and gpt-5.4-mini are not served (the proxy sent those requests
# to api.openai.com).
SUPPORTED_MODELS = {
    "claude-haiku-5-5",
    "claude-opus-5-6",
    "claude-sonnet-5-5",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-6-luna",
    "gpt-6.3-astra",
    *HELIUM_MODELS,
    "grok-4.7-high",
}


def _normalize_model(model: str) -> str:
    raw = str(model or "").strip()
    if raw.startswith("codexexecapi:"):
        raw = raw.split(":", 1)[1].strip()
    if not raw:
        raise RuntimeError("CodexExecAPI provider requires a model - no fallback defaults allowed")
    if raw not in SUPPORTED_MODELS:
        raise RuntimeError(
            f"CodexExecAPI model '{raw}' is not supported. "
            f"Supported models: {', '.join(sorted(SUPPORTED_MODELS))}"
        )
    return raw


def _is_claude(model: Any) -> bool:
    return str(model or "").startswith("claude-")


def _is_grok(model: Any) -> bool:
    return str(model or "").startswith("grok-")


def _resolve_provider_url(model: str) -> str:
    """The CodexExecAPI address comes only from CODEX_EXEC_API_URL.

    fpf_config.yaml provider_urls is not consulted for this provider.
    """
    base = str(os.getenv("CODEX_EXEC_API_URL") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("CODEX_EXEC_API_URL is required for CodexExecAPI provider")
    if model in HELIUM_MODELS:
        return base.removesuffix("/v1") + f"/v1beta/models/{model}:generateContent"
    path = "/v1/messages" if _is_claude(model) else "/v1/chat/completions" if _is_grok(model) else "/v1/responses"
    return base.removesuffix("/v1") + path


def _extract_bearer_token(headers: Optional[Dict[str, Any]]) -> str:
    """The token comes only from the Authorization header FPF builds from CODEXEXECAPI_API_KEY."""
    auth = str((headers or {}).get("Authorization") or "").strip()
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        raise RuntimeError("CodexExecAPI provider requires an Authorization: Bearer header")
    return token


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "429",
            "rate limit",
            "timeout",
            "timed out",
            "502",
            "503",
            "504",
            "connection",
            "network",
        )
    )


def build_payload(prompt: str, cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    model_to_use = _normalize_model(str(cfg.get("model") or ""))
    if _is_claude(model_to_use):
        payload, headers = claude.build_payload(prompt, {**cfg, "model": model_to_use})
        payload.pop("service_tier", None)  # An API-key setting; the proxy uses a Claude login
        return payload, headers
    request_json = bool(cfg.get("json")) if cfg.get("json") is not None else (bool(cfg.get("json_output")) if cfg.get("json_output") is not None else False)
    final_prompt = prompt
    if request_json:
        final_prompt = (
            "Return only a single valid JSON object. "
            "Do not include prose or Markdown fences.\n\n"
            + prompt
        )

    if model_to_use in HELIUM_MODELS:
        # CLIProxyAPI's exact model name selects the thinking level. Its Gemini
        # endpoint preserves search evidence and reports thinking separately.
        config = {"thinkingConfig": {"includeThoughts": True}}
        limit = cfg.get("max_completion_tokens") or cfg.get("max_output_tokens") or cfg.get("max_tokens")
        if limit is not None:
            config["maxOutputTokens"] = int(limit)
        return {
            "model": model_to_use,
            "systemInstruction": {"parts": [{"text": (
                "Use Google Search before writing the answer, even when the input includes links. "
                "Verify claims against the search results. Keep the requested format and length."
            )}]},
            "contents": [{"role": "user", "parts": [{"text": final_prompt}]}],
            # Use the Gemini REST spelling on CLIProxyAPI for Helium.
            "tools": [{"googleSearch": {}}],
            "generationConfig": config,
        }, None

    if _is_grok(model_to_use):
        # The model's name sets its effort. Cursor takes no output limit or temperature.
        return {
            "model": model_to_use,
            "messages": [{"role": "user", "content": final_prompt}],
            "tools": [{"type": "web_search"}],
            "stream": False,
        }, None

    reasoning_effort = (
        (cfg.get("reasoning") or {}).get("effort")
        or cfg.get("reasoning_effort")
        or "medium"
    )
    # The proxy's Codex login accepts no output limit or temperature, so neither is sent.
    payload: Dict[str, Any] = {
        "model": model_to_use,
        "input": [{"role": "user", "content": final_prompt}],
        "tools": [{"type": "web_search"}],
        "tool_choice": "auto",
        "reasoning": {"effort": reasoning_effort},
        "service_tier": "default",
        "store": False,
        "stream": False,
    }
    return payload, None


def _from_chat(raw_json: Dict[str, Any]) -> Dict[str, Any]:
    """Grok's chat answer in the Responses shape FPF reads: its searches, then its text."""
    if not isinstance(raw_json, dict) or not raw_json.get("choices"):
        return raw_json
    usage = raw_json.get("usage") or {}
    text = str((raw_json["choices"][0].get("message") or {}).get("content") or "")
    return {
        "id": raw_json.get("id"),
        "model": raw_json.get("model"),
        "status": "completed",
        "output": [
            *(raw_json.get("web_search_calls") or []),
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ],
        "usage": {
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "input_tokens_details": usage.get("prompt_tokens_details") or {},
            "output_tokens_details": usage.get("completion_tokens_details") or {},
            "model_calls": usage.get("model_calls"),
        },
    }


def _answer_text(raw_json: Dict[str, Any]) -> str:
    """Join the answer's messages, leaving out the model's progress notes ("commentary")."""
    messages = []
    for item in raw_json.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message" or item.get("phase") == "commentary":
            continue
        text = "".join(
            str(part.get("text") or part.get("refusal") or "")
            for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") in ("output_text", "refusal")
        )
        if text:
            messages.append(text)
    return "\n\n".join(messages)


def _read_response(raw_json: Any) -> Dict[str, Any]:
    if not isinstance(raw_json, dict):
        raise RuntimeError("CodexExecAPI returned non-object JSON")
    if raw_json.get("error"):
        raise RuntimeError(f"CodexExecAPI returned an error: {raw_json['error']}")
    text = _answer_text(raw_json)
    if not text:
        raise RuntimeError(f"CodexExecAPI returned no answer text (status: {raw_json.get('status')})")
    raw_json["output_text"] = text
    return raw_json


def _helium_answer(post, payload: Dict[str, Any]) -> Dict[str, Any]:
    # generateContent carries the model in the URL only.
    response = post({k: v for k, v in payload.items() if k != "model"})
    candidate = (response.get("candidates") or [{}])[0]
    if candidate.get("finishReason") != "STOP":
        raise RuntimeError(f"Helium did not complete its answer: {candidate.get('finishReason')}")
    parts = (candidate.get("content") or {}).get("parts") or []
    answer = "".join(p.get("text") or "" for p in parts if not p.get("thought")).strip()
    if not answer:
        raise RuntimeError("Helium returned no answer text")
    grounding = candidate.get("groundingMetadata") or {}
    if not (grounding.get("webSearchQueries") or grounding.get("groundingChunks")):
        raise RuntimeError("Helium returned no Google Search evidence")
    if not (response.get("usageMetadata") or {}).get("thoughtsTokenCount"):
        raise RuntimeError("Helium returned no thinking usage")
    return {**response, "model": payload["model"], "output_text": answer}


def execute_and_verify(
    provider_url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, Any]],
    verify_helpers,
    timeout: Optional[int] = None,
    max_retries: int = 3,
    retry_delay: float = 1.0,
) -> Dict[str, Any]:
    url = _resolve_provider_url(payload["model"])
    hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {_extract_bearer_token(headers)}"}
    if _is_claude(payload["model"]):
        hdrs["anthropic-version"] = str((headers or {}).get("anthropic-version") or claude.DEFAULT_VERSION)
    last_error: Optional[Exception] = None
    base_delay_ms = int(retry_delay * 1000)
    max_delay_ms = 30000

    def post(body: Dict[str, Any]) -> Dict[str, Any]:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
        with urllib.request.urlopen(req, **({} if timeout is None else {"timeout": timeout})) as resp:
            return json.loads(resp.read().decode("utf-8"))

    for attempt in range(1, max_retries + 1):
        try:
            LOG.info("CodexExecAPI request attempt %d/%d to %s", attempt, max_retries, url)
            if _is_claude(payload["model"]):
                response = claude.complete_answer(post, payload)
            elif payload["model"] in HELIUM_MODELS:
                response = _helium_answer(post, payload)
            else:
                response = _read_response(_from_chat(post(payload)))
            verify_helpers.assert_grounding_and_reasoning(response, provider=sys.modules[__name__])
            return response
        except urllib.error.HTTPError as he:
            try:
                msg = he.read().decode("utf-8", errors="ignore")
            except Exception:
                msg = ""
            last_error = RuntimeError(f"HTTP error {getattr(he, 'code', '?')}: {getattr(he, 'reason', '?')} - {msg}")
        except Exception as exc:
            last_error = exc

        if attempt < max_retries and last_error is not None and _is_transient_error(last_error):
            delay_ms = min(base_delay_ms * (2 ** (attempt - 1)), max_delay_ms)
            time.sleep(random.uniform(0, delay_ms) / 1000.0)
            continue
        if last_error is not None:
            raise RuntimeError(f"CodexExecAPI request failed: {last_error}") from last_error

    raise RuntimeError("CodexExecAPI request failed after all retries")


def parse_response(raw_json: Dict[str, Any]) -> str:
    if _is_claude(raw_json.get("model")):
        return claude.parse_response(raw_json)
    return str(raw_json["output_text"])


def extract_reasoning(raw_json: Dict[str, Any]) -> Optional[str]:
    if raw_json.get("model") in HELIUM_MODELS:
        count = (raw_json.get("usageMetadata") or {}).get("thoughtsTokenCount")
        return f"Gemini thinking tokens: {count}" if count else None
    if _is_claude(raw_json.get("model")):
        return claude.extract_reasoning(raw_json)
    usage = raw_json.get("usage") or {}
    tokens = int((usage.get("output_tokens_details") or {}).get("reasoning_tokens") or 0)
    return f"CodexExec reasoning proof: reasoning_output_tokens={tokens}" if tokens > 0 else None
