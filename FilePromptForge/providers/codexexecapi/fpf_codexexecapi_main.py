"""
CodexExecAPI provider adapter for FPF.

This provider sends OpenAI Responses requests to the private CLIProxyAPI instead
of the public OpenAI API. A Responses answer lists every web search, so FPF can
count them; the Chat Completions answer it used before left them out.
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

LOG = logging.getLogger("fpf_codexexecapi_main")

REQUIRES_GROUNDING = True
REQUIRES_REASONING = True
# The models the live CLIProxyAPI serves and that pass FPF's grounding and reasoning checks
# through it. gpt-5.5, gpt-5.4 and gpt-5.4-mini are not served (the proxy sent those requests
# to api.openai.com); Claude Haiku 5.5 is served but returns no grounding evidence.
SUPPORTED_MODELS = {
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-6-luna",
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


def _resolve_provider_url() -> str:
    """The CodexExecAPI address comes only from CODEX_EXEC_API_URL.

    fpf_config.yaml provider_urls is not consulted for this provider.
    """
    base = str(os.getenv("CODEX_EXEC_API_URL") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("CODEX_EXEC_API_URL is required for CodexExecAPI provider")
    return base.removesuffix("/v1") + "/v1/responses"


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
    request_json = bool(cfg.get("json")) if cfg.get("json") is not None else (bool(cfg.get("json_output")) if cfg.get("json_output") is not None else False)
    final_prompt = prompt
    if request_json:
        final_prompt = (
            "Return only a single valid JSON object. "
            "Do not include prose or Markdown fences.\n\n"
            + prompt
        )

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
        "store": False,
        "stream": False,
    }
    return payload, None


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


def execute_and_verify(
    provider_url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, Any]],
    verify_helpers,
    timeout: Optional[int] = None,
    max_retries: int = 3,
    retry_delay: float = 1.0,
) -> Dict[str, Any]:
    url = _resolve_provider_url()
    token = _extract_bearer_token(headers)
    body = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    last_error: Optional[Exception] = None
    base_delay_ms = int(retry_delay * 1000)
    max_delay_ms = 30000

    for attempt in range(1, max_retries + 1):
        try:
            LOG.info("CodexExecAPI request attempt %d/%d to %s", attempt, max_retries, url)
            req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
            if timeout is None:
                resp_ctx = urllib.request.urlopen(req)
            else:
                resp_ctx = urllib.request.urlopen(req, timeout=timeout)
            with resp_ctx as resp:
                raw = resp.read().decode("utf-8")
                raw_json = json.loads(raw)
            response = _read_response(raw_json)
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
    return str(raw_json["output_text"])


def extract_reasoning(raw_json: Dict[str, Any]) -> Optional[str]:
    usage = raw_json.get("usage") or {}
    tokens = int((usage.get("output_tokens_details") or {}).get("reasoning_tokens") or 0)
    return f"CodexExec reasoning proof: reasoning_output_tokens={tokens}" if tokens > 0 else None
