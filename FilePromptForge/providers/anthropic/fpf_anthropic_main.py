"""
Anthropic provider adapter for FPF.

Guarantees (non-configurable):
- Server-side web search is always requested via web_search_20250305.
- Thinking is always enabled; only the budget may be tuned.
- Requests fail fast if the model is not whitelisted.
"""

from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Tuple, Optional, Any, List
from urllib.parse import quote, urlsplit
import sys
import json
import logging
import random
import re
import time
import urllib.request
import urllib.error

LOG = logging.getLogger("fpf_anthropic_main")

ALLOWED_PREFIXES = ("claude-",)
# NO DEFAULT_MODEL - GUI is the only source of truth
DEFAULT_VERSION = "2023-06-01"
WEB_SEARCH_TOOL = "web_search_20250305"
# Lets Claude open a page it found or was given; a search only shows it extracts. There is no
# charge beyond the tokens read, so the limits keep those in hand. (PDFs don't count towards
# max_content_tokens.) At 30,000 tokens a page, most journal papers were cut before their tables.
WEB_FETCH_TOOL = {
    "type": "web_fetch_20250910",
    "name": "web_fetch",
    "max_uses": 16,
    "max_content_tokens": 60_000,
}
# A brief can name a dozen sources, and a page that fails to open counts too. Deep reports may open more.
DEEP_EFFORTS = {"high", "xhigh", "max"}
DEEP_PAGE_OPENINGS = 20
# The tool refuses any address that isn't written out in the request or a search result, so a paper
# named only by its DOI needs one. It has to be the publisher's: at doi.org's own address, four of a
# brief's nine papers were refused with too_many_requests every time.
_DOI = re.compile(r"\b10\.\d{4,9}/[^\s,;<>\"'()\]]+")
_LINK = re.compile(r"https?://[^\s<>\"'\])]+")
DOI_LINKS_NOTE = "You can open the sources this request names by DOI at these addresses:"
MAX_DOI_LINKS = 30
DOI_LOOKUP_SECONDS = 5
SEARCH_NOTE = (
    "Search the web before you answer, also when you judge or combine texts: an answer without a web search "
    "isn't accepted."
)
SOURCES_NOTE = (
    "When you write a report: open the pages the request names and those your main claims depend "
    "on, instead of relying on search extracts. Name each source where you use it and link its web "
    "address. Readers can't see your search tool's index numbers (such as 43-2), so never write them."
)
# Claude 5 spends its thinking out of max_tokens. The configured limit is meant for the answer,
# so thinking gets room of its own: Haiku once thought through 59,000 tokens and wrote nothing,
# and with several whole papers to weigh it used 74,200.
CLAUDE_5_THINKING_TOKENS = 112_000
CLAUDE_5_MAX_OUTPUT_TOKENS = 128_000
# Sent once when the limit is reached before the answer is complete, so the research isn't lost.
# An answer that had hardly begun is written again; a longer one goes on where it stopped.
SHORT_BEGINNING = 4_000
WRITE_NOW = (
    "You reached the output limit before your answer was complete, so nothing of it was used. Don't research "
    "further. Using what you have found so far, write the complete answer to the request above now."
)
GO_ON = (
    "Your answer reached the output limit and stopped. Don't research further. Go on exactly where it stops, "
    "without repeating anything or remarking on this. The last line that arrived is:\n"
)
# Sent once when Claude answered from memory, because FPF refuses an answer without a web search.
SEARCH_FIRST = (
    "You answered without searching the web, so your answer can't be used. Search the web now to check what your "
    "answer depends on most. Then give the complete answer to the request above again, in the format it asks for."
)


def _normalize_model(model: str) -> str:
    raw = model or ""
    return raw.split(":", 1)[0]


def _registered_address(doi: str) -> str:
    """The publisher's page a DOI leads to, from doi.org's own lookup, or doi.org's address without an answer."""
    lookup = urllib.request.Request(
        f"https://doi.org/api/handles/{quote(doi, safe='/')}?type=URL", headers={"User-Agent": "FilePromptForge"}
    )
    try:
        with urllib.request.urlopen(lookup, timeout=DOI_LOOKUP_SECONDS) as answer:
            values = json.loads(answer.read().decode("utf-8")).get("values") or []
        address = next(str(value["data"]["value"]) for value in values if value.get("type") == "URL")
        if _LINK.fullmatch(address):
            return address
    except Exception as exc:
        LOG.info("No publisher's address for DOI %s: %s", doi, exc)
    return f"https://doi.org/{doi}"


def _doi_links(prompt: str) -> List[str]:
    """An address for each DOI the prompt gives without one, in order."""
    links = " ".join(_LINK.findall(prompt))
    dois = dict.fromkeys(match.group(0).rstrip(".,;:") for match in _DOI.finditer(prompt))
    unlinked = [doi for doi in dois if doi not in links][:MAX_DOI_LINKS]
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(_registered_address, unlinked))


def _translate_sampling(cfg: Dict) -> Dict[str, Any]:
    out: Dict[str, Any] = {}

    if cfg.get("max_completion_tokens") is not None:
        out["max_tokens"] = int(cfg["max_completion_tokens"])
    elif cfg.get("max_tokens") is not None:
        out["max_tokens"] = int(cfg["max_tokens"])
    else:
        raise RuntimeError("Anthropic requests must set max_tokens; none provided")

    if cfg.get("temperature") is not None:
        out["temperature"] = float(cfg["temperature"])
    if cfg.get("top_p") is not None:
        out["top_p"] = float(cfg["top_p"])
    if cfg.get("top_k") is not None:
        out["top_k"] = int(cfg["top_k"])

    return out


def _build_thinking(cfg: Dict, max_tokens: int) -> Dict[str, Any]:
    budget = None
    try:
        budget = (cfg.get("thinking") or {}).get("budget_tokens")
    except Exception:
        budget = None
    if budget is None:
        try:
            budget = (cfg.get("reasoning") or {}).get("budget_tokens")
        except Exception:
            budget = None
    if budget is None:
        budget = cfg.get("thinking_budget_tokens")

    if budget is None:
        # Derive a budget from the requested max_tokens rather than a fixed placeholder
        derived = max_tokens - 256 if max_tokens and max_tokens > 512 else max_tokens // 2 if max_tokens else 0
        budget = derived

    budget_int = int(budget)

    # Keep thinking budget within the token envelope
    if max_tokens and budget_int >= max_tokens:
        budget_int = max_tokens - 256 if max_tokens > 512 else max_tokens // 2 or 256
    if budget_int < 256:
        budget_int = 256

    return {"type": "enabled", "budget_tokens": budget_int}


def build_payload(prompt: str, cfg: Dict) -> Tuple[Dict, Optional[Dict]]:
    model_cfg = cfg.get("model")
    if not model_cfg:
        raise RuntimeError("Anthropic provider requires 'model' in config - no fallback defaults allowed")
    model_to_use = _normalize_model(model_cfg)

    request_json = bool(cfg.get("json")) if cfg.get("json") is not None else False
    if request_json:
        json_instr = (
            "Return only a single valid JSON object. Do not include prose or fences. "
            "Output must be strictly valid JSON."
        )
        final_prompt = f"{json_instr}\n\n{prompt}"
    else:
        final_prompt = prompt

    sampling = _translate_sampling(cfg)
    thinking = _build_thinking(cfg, sampling["max_tokens"])

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": final_prompt}
            ],
        }
    ]

    payload: Dict[str, Any] = {
        "model": model_to_use,
        "messages": messages,
        "max_tokens": sampling["max_tokens"],
        "tools": [
            {
                # Anthropic server-side web search tool requires name="web_search"
                "type": WEB_SEARCH_TOOL,
                "name": "web_search",
            }
        ],
        # Do not force tool_choice when thinking is enabled (API rejects that combo); rely on validation to enforce search usage
        "tool_choice": {"type": "auto"},
        # Hard-enforce thinking
        "thinking": thinking,
    }

    # Optional sampler knobs
    for k in ("temperature", "top_p", "top_k"):
        if k in sampling:
            payload[k] = sampling[k]

    if model_to_use.startswith(("claude-fable-5", "claude-opus-5", "claude-sonnet-5", "claude-haiku-5")):
        # These models leave the thinking text out unless a summary is asked for.
        payload["thinking"] = {"type": "adaptive", "display": "summarized"}
        payload["service_tier"] = "standard_only"
        payload["max_tokens"] = max(
            payload["max_tokens"],
            min(payload["max_tokens"] + CLAUDE_5_THINKING_TOKENS, CLAUDE_5_MAX_OUTPUT_TOKENS),
        )
        for name in ("temperature", "top_p", "top_k"):
            payload.pop(name, None)
        effort = (cfg.get("reasoning") or {}).get("effort")
        if effort:
            payload["output_config"] = {"effort": effort}
        payload["system"] = SEARCH_NOTE
        if not request_json:
            opener = dict(WEB_FETCH_TOOL)
            if effort in DEEP_EFFORTS:
                opener["max_uses"] = DEEP_PAGE_OPENINGS
            payload["tools"].append(opener)
            if links := _doi_links(prompt):
                messages[0]["content"].append({"type": "text", "text": "\n".join([DOI_LINKS_NOTE, *links])})
            payload["system"] += " " + SOURCES_NOTE

    # Allow system prompt passthrough when provided
    if cfg.get("system"):
        payload["system"] = cfg.get("system")

    headers = {
        "anthropic-version": cfg.get("anthropic_version") or DEFAULT_VERSION
    }
    beta = cfg.get("anthropic_beta")
    if beta:
        headers["anthropic-beta"] = beta

    return payload, headers


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    transient = [
        "429",
        "rate limit",
        "timeout",
        "timed out",
        "502",
        "503",
        "504",
        "connection",
        "network",
        "temporarily unavailable",
        "service unavailable",
        "overloaded",
        "api_error",
    ]
    return any(tok in msg for tok in transient)


def extract_reasoning(raw_json: Dict) -> Optional[str]:
    if not isinstance(raw_json, dict):
        return None

    # Explicit reasoning or thinking fields
    thinking = raw_json.get("thinking") or raw_json.get("reasoning")
    if isinstance(thinking, str) and thinking.strip():
        return thinking.strip()

    thoughts: List[str] = []
    texts: List[str] = []
    for block in raw_json.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("thinking", "reasoning", "analysis", "redacted_thinking"):
            t = block.get("thinking") or block.get("text") or block.get("content") or block.get("reason")
            if isinstance(t, str) and t.strip():
                thoughts.append(t.strip())
        elif btype == "text":
            # Used only when the answer holds no thinking text
            t = block.get("text")
            if isinstance(t, str) and t.strip():
                texts.append(t.strip())
    return "\n\n".join(thoughts or texts) or None


def _with_links(block: Dict[str, Any], following: str = "") -> str:
    """A text block followed by links to the pages Claude cites for it, unless Claude links them next."""
    text = str(block.get("text") or "")
    links: List[str] = []
    for citation in block.get("citations") or []:
        address = str((citation or {}).get("url") or "")
        url = address.replace("(", "%28").replace(")", "%29")
        if url and address not in following[:400]:
            link = f"[{urlsplit(url).netloc.removeprefix('www.') or 'source'}]({url})"
            if link not in links:
                links.append(link)
    if not links:
        return text
    body = text.rstrip()
    return f"{body} ({'; '.join(links)}){text[len(body):]}"


def _join_text(blocks: List[Dict[str, Any]], render: Callable[[Dict[str, Any], str], str]) -> str:
    """Join text blocks. Claude starts a new block at every citation, often inside a sentence,
    so neighbours are joined as they are, with a space after a finished sentence. Only blocks
    with something between them are set apart."""
    joined = ""
    apart = False
    for index, block in enumerate(blocks):
        if block.get("type") != "text":
            apart = bool(joined)
            continue
        after = blocks[index + 1] if index + 1 < len(blocks) else {}
        text = render(block, str(after.get("text") or ""))
        if text:
            sentence_ended = joined.endswith((".", "!", "?")) and text[0].isalpha()
            joined += ("\n\n" if apart else " " if sentence_ended else "") + text
            apart = False
    return joined.strip()


def _as_written(block: Dict[str, Any], _following: str) -> str:
    return str(block.get("text") or "")


def _answer_text(raw_json: Dict[str, Any]) -> str:
    """The text Claude wrote after its last search, with its sources as links.

    Text written between searches is a progress note, unless it's longer than what follows."""
    blocks = [block for block in raw_json.get("content") or [] if isinstance(block, dict)]
    after_last_search = 0
    for index, block in enumerate(blocks):
        if str(block.get("type") or "").endswith(("tool_use", "tool_result")):
            after_last_search = index + 1
    plain = _join_text(blocks[after_last_search:], _as_written)
    if len(plain) < len(_join_text(blocks[:after_last_search], _as_written)):
        after_last_search = 0
        plain = _join_text(blocks, _as_written)
    if plain.startswith(("{", "```json")):
        return plain  # A JSON answer: a link could break it
    return _join_text(blocks[after_last_search:], _with_links)


def parse_response(raw_json: Dict) -> str:
    if not isinstance(raw_json, dict):
        return str(raw_json)
    return _answer_text(raw_json)


def _add_usage(total: Dict[str, Any], more: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(total)
    for key, value in more.items():
        old = result.get(key)
        if isinstance(value, dict):
            result[key] = _add_usage(old if isinstance(old, dict) else {}, value)
        elif isinstance(value, int) and not isinstance(value, bool):
            result[key] = value + (old if isinstance(old, int) else 0)
        elif value is not None:
            result[key] = value
    return result


def _calls(usage: Dict[str, Any]) -> List[List[int]]:
    """Each request's [prompt, cached, output, written to the cache for 5 minutes, for an hour] tokens."""
    if usage.get("model_calls"):
        return usage["model_calls"]
    cached, written = usage.get("cache_read_input_tokens") or 0, usage.get("cache_creation_input_tokens") or 0
    for_an_hour = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    prompt = (usage.get("input_tokens") or 0) + cached + written
    return [[prompt, cached, usage.get("output_tokens") or 0, written - for_an_hour, for_an_hour]]


def _sum_usage(first: Dict[str, Any], more: Dict[str, Any]) -> Dict[str, Any]:
    """The usage of both, with every request listed: the size of one decides whether it is charged as a long prompt."""
    return {**_add_usage(first, more), "model_calls": [*_calls(first), *_calls(more)]}


def _finished_research(content: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The content up to its last finished search or page: a cut-off block can't be sent back."""
    kept = list(content)
    while kept and not str(kept[-1].get("type") or "").endswith("tool_result"):
        kept.pop()
    return kept


def _whole_lines(content: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The content without the line that was being written, which Claude then writes again."""
    kept = list(content)
    for index in range(len(kept) - 1, -1, -1):
        if kept[index].get("type") != "text":
            break
        text = str(kept[index].get("text") or "")
        end = text.rfind("\n") + 1
        if text[:end].strip():
            return [*kept[:index], {**kept[index], "text": text[:end]}]
    return kept


def complete_answer(
    post: Callable[[Dict[str, Any]], Dict[str, Any]], payload: Dict[str, Any], ask_to_search: bool = True
) -> Dict[str, Any]:
    """Send the request, and go on when Claude hasn't written its answer yet.

    It pauses after many searches ("pause_turn"), or it reaches the output limit; then it is asked
    once to write from what it has found, or to go on with an answer that stopped halfway. An answer
    written without any search is asked for once more, with a search.
    Returns one answer holding every part's content and the sum of their usage."""
    raw_json = post(payload)
    asked_again = False
    while isinstance(raw_json, dict):
        content = raw_json.get("content") or []
        if raw_json.get("stop_reason") == "pause_turn":
            LOG.info("Claude paused after %d content blocks; continuing the same answer", len(content))
            request = {**payload, "messages": [*payload["messages"], {"role": "assistant", "content": content}]}
        elif raw_json.get("stop_reason") == "max_tokens" and not asked_again and content:
            asked_again = True
            writing = content[-1].get("type") == "text"
            research = _finished_research(content)
            going_on = writing and not (research and len(_answer_text({"content": content[len(research):]})) < SHORT_BEGINNING)
            if going_on:
                content = _whole_lines(content)
                last_line = _join_text(content, _as_written).splitlines()[-1][-300:]
                LOG.warning("Claude's answer stopped at max_tokens=%s; asking it to go on", payload.get("max_tokens"))
            elif research:
                content = research
                LOG.warning("Claude reached max_tokens=%s before writing; asking it to write from its research", payload.get("max_tokens"))
            else:
                break
            request = {
                **payload,
                "tool_choice": {"type": "none"},
                "messages": [
                    *payload["messages"],
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": GO_ON + last_line if going_on else WRITE_NOW},
                ],
            }
        else:
            break
        more = post(request)
        added = more.get("content") or []
        if asked_again and going_on:  # Its thoughts in between would split the sentence or table it goes on with.
            added = [block for block in added if block.get("type") == "text"]
        raw_json = {
            **more,
            "content": [*content, *added],
            "usage": _sum_usage(raw_json.get("usage") or {}, more.get("usage") or {}),
        }
    if not isinstance(raw_json, dict):
        raise RuntimeError("Claude returned non-object JSON")
    if raw_json.get("stop_reason") == "refusal":
        raise RuntimeError(f"Claude declined the request: {raw_json.get('stop_details') or 'no reason given'}")
    if not _answer_text(raw_json):
        raise RuntimeError(f"Claude returned no answer text (stop reason: {raw_json.get('stop_reason')})")
    if raw_json.get("stop_reason") == "max_tokens":
        if raw_json["content"][-1].get("type") != "text":
            # Still thinking or searching: any text so far is progress notes, not the answer.
            raise RuntimeError(f"Claude reached max_tokens={payload.get('max_tokens')} before writing its answer")
        LOG.warning("Claude's answer was cut off at max_tokens=%s", payload.get("max_tokens"))
    content = raw_json["content"]
    if ask_to_search and payload.get("tools") and not any(block.get("type") == "server_tool_use" for block in content):
        LOG.warning("Claude answered without a web search; asking it to search and answer again")
        messages = [
            *payload["messages"],
            {"role": "assistant", "content": content},
            {"role": "user", "content": SEARCH_FIRST},
        ]
        again = complete_answer(post, {**payload, "messages": messages}, ask_to_search=False)
        return {
            **again,
            "content": [*(block for block in content if block.get("type") != "text"), *again["content"]],
            "usage": _sum_usage(raw_json.get("usage") or {}, again.get("usage") or {}),
        }
    return raw_json


def execute_and_verify(provider_url: str, payload: Dict, headers: Optional[Dict], verify_helpers, timeout: Optional[int] = None, max_retries: int = 3, retry_delay: float = 1.0) -> Dict:
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    if "anthropic-version" not in hdrs:
        hdrs["anthropic-version"] = DEFAULT_VERSION

    # Use provided retry_delay as base, converted to ms
    base_delay_ms = retry_delay * 1000
    max_delay_ms = max(base_delay_ms * 4, 120000)  # Max 2 minutes or 4x base delay
    last_error: Optional[Exception] = None

    def post(body: Dict[str, Any]) -> Dict[str, Any]:
        req = urllib.request.Request(provider_url, data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
        with urllib.request.urlopen(req, **({} if timeout is None else {"timeout": timeout})) as resp:
            return json.loads(resp.read().decode("utf-8"))

    for attempt in range(1, max_retries + 1):
        try:
            LOG.debug("Anthropic request attempt %d/%d to %s", attempt, max_retries, provider_url)
            raw_json = complete_answer(post, payload)
            # Use the actual module object so validation can see extract_reasoning
            provider_mod = sys.modules.get(__name__) or __import__(__name__)
            verify_helpers.assert_grounding_and_reasoning(raw_json, provider=provider_mod)
            return raw_json
        except urllib.error.HTTPError as he:
            try:
                msg = he.read().decode("utf-8", errors="ignore")
            except Exception:
                msg = ""
            last_error = RuntimeError(f"HTTP error {getattr(he, 'code', '?')}: {getattr(he, 'reason', '?')} - {msg}")

            if attempt < max_retries and _is_transient_error(last_error):
                delay_ms = min(base_delay_ms * (2 ** (attempt - 1)), max_delay_ms)
                delay_ms = random.uniform(0, delay_ms)
                time.sleep(delay_ms / 1000.0)
                continue
            raise last_error from he
        except Exception as e:
            last_error = RuntimeError(f"HTTP request failed: {e}")
            if attempt < max_retries and _is_transient_error(e):
                delay_ms = min(base_delay_ms * (2 ** (attempt - 1)), max_delay_ms)
                delay_ms = random.uniform(0, delay_ms)
                time.sleep(delay_ms / 1000.0)
                continue
            raise last_error from e

    if last_error:
        raise last_error
    raise RuntimeError("HTTP request failed after all retries")


def list_available_models(api_key: str, api_base: str = "https://api.anthropic.com", version: str = DEFAULT_VERSION) -> List[str]:
    url = api_base.rstrip("/") + "/v1/models"
    hdrs = {
        "x-api-key": api_key,
        "anthropic-version": version,
    }
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    with urllib.request.urlopen(req) as resp:
        raw = resp.read().decode("utf-8")
        data = json.loads(raw)
    models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
    return models


if __name__ == "__main__":
    import argparse
    import os
    
    # --- ARGPARSE DEBUG START ---
    try:
        import sys
        print(f"[FPF ANTHROPIC DEBUG] PID={os.getpid()} sys.argv: {sys.argv}", file=sys.stderr, flush=True)
    except Exception:
        pass
    # ---------------------------------------------

    parser = argparse.ArgumentParser(description="Anthropic provider utilities for FPF")
    parser.add_argument("--list-models", action="store_true", help="List available models using ANTHROPIC_API_KEY")
    parser.add_argument("--api-base", default="https://api.anthropic.com", help="Override API base URL")
    parser.add_argument("--version", default=DEFAULT_VERSION, help="Anthropic API version header")
    
    # --- ARGPARSE TRAP ---
    try:
        args = parser.parse_args()
    except SystemExit as e:
        print(f"[FPF ANTHROPIC DEBUG] PID={os.getpid()} argparse raised SystemExit: {e}", file=sys.stderr, flush=True)
        if str(e) == "2":
            print(f"[FPF ANTHROPIC DEBUG] PID={os.getpid()} EXIT CODE 2 DETECTED FROM ARGPARSE! Missing arguments or invalid flags.", file=sys.stderr, flush=True)
        raise
    except Exception as e:
        print(f"[FPF ANTHROPIC DEBUG] PID={os.getpid()} argparse raised Exception: {e}", file=sys.stderr, flush=True)
        raise
    # --------------------------------------

    if args.list_models:
        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise SystemExit("ANTHROPIC_API_KEY not set in environment")
        try:
            models = list_available_models(api_key, api_base=args.api_base, version=args.version)
            print(json.dumps(models, indent=2))
        except Exception as exc:
            raise SystemExit(f"Failed to list models: {exc}")
