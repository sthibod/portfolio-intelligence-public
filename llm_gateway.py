"""
LLM gateway — single entry point for synchronous Anthropic Messages calls.

Owns retry/backoff, credit-exhaustion detection, response extraction, and a
process-wide usage ledger. Callers should not import anthropic directly for
messages.create; use gateway.call() instead.

Batch calls (client.messages.batches.*) are out of scope for this module and
continue to live in batch_client.py.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

import anthropic

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class CreditExhaustedError(Exception):
    """Raised when the Anthropic API credit balance is too low to continue."""
    pass


# ---------------------------------------------------------------------------
# Defaults (override per-call via keyword args)
# ---------------------------------------------------------------------------
DEFAULT_MAX_RETRIES = 5
DEFAULT_RETRY_DELAY = 30  # seconds (initial backoff, multiplied by attempt)
DEFAULT_MIN_RETRY_WAIT = 30  # floor for any retry wait
DEFAULT_RATE_LIMIT_MIN_WAIT = 60  # floor specifically for rate-limit backoff


# ---------------------------------------------------------------------------
# Response types
# ---------------------------------------------------------------------------
@dataclass
class GatewayUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    search_count: int = 0


@dataclass
class GatewayResponse:
    """Result of a single synchronous messages.create call.

    - text: concatenation of all "text" content blocks, stripped.
    - usage: normalized token/search counts (never raises on missing fields).
    - stop_reason: from the raw response (e.g. "end_turn", "tool_use").
    - model: the model id the API reported.
    - raw: the underlying SDK response object. Consumers that need tool_use
      blocks or other structured content (e.g. the agent loop) read this.
    """

    text: str
    model: str
    usage: GatewayUsage
    stop_reason: str
    raw: Any


# ---------------------------------------------------------------------------
# Process-wide ledger
# ---------------------------------------------------------------------------
@dataclass
class UsageLedger:
    calls: int = 0
    retries: int = 0
    rate_limit_retries: int = 0
    api_error_retries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    search_count: int = 0
    # Per-model call counts for quick sanity-checking
    calls_by_model: dict[str, int] = field(default_factory=dict)


_LEDGER = UsageLedger()
_LEDGER_LOCK = Lock()


def get_ledger_snapshot() -> UsageLedger:
    """Return a copy of the current ledger. Safe to call concurrently."""
    with _LEDGER_LOCK:
        return UsageLedger(
            calls=_LEDGER.calls,
            retries=_LEDGER.retries,
            rate_limit_retries=_LEDGER.rate_limit_retries,
            api_error_retries=_LEDGER.api_error_retries,
            input_tokens=_LEDGER.input_tokens,
            output_tokens=_LEDGER.output_tokens,
            cache_creation_input_tokens=_LEDGER.cache_creation_input_tokens,
            cache_read_input_tokens=_LEDGER.cache_read_input_tokens,
            search_count=_LEDGER.search_count,
            calls_by_model=dict(_LEDGER.calls_by_model),
        )


def reset_ledger() -> None:
    """Reset the ledger to zeros. Intended for tests."""
    global _LEDGER
    with _LEDGER_LOCK:
        _LEDGER = UsageLedger()


def _record(usage: GatewayUsage, model: str, retries: int,
            rate_limit_retries: int, api_error_retries: int) -> None:
    with _LEDGER_LOCK:
        _LEDGER.calls += 1
        _LEDGER.retries += retries
        _LEDGER.rate_limit_retries += rate_limit_retries
        _LEDGER.api_error_retries += api_error_retries
        _LEDGER.input_tokens += usage.input_tokens
        _LEDGER.output_tokens += usage.output_tokens
        _LEDGER.cache_creation_input_tokens += usage.cache_creation_input_tokens
        _LEDGER.cache_read_input_tokens += usage.cache_read_input_tokens
        _LEDGER.search_count += usage.search_count
        _LEDGER.calls_by_model[model] = _LEDGER.calls_by_model.get(model, 0) + 1


# ---------------------------------------------------------------------------
# Tool helpers
# ---------------------------------------------------------------------------
def web_search_tool(max_uses: int) -> dict:
    """The canonical server-side web_search tool block."""
    return {
        "type": "web_search_20250305",
        "name": "web_search",
        "max_uses": max_uses,
    }


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------
def _extract(response: Any) -> tuple[str, GatewayUsage, str, str]:
    """Pull text, usage, stop_reason, and model from a raw SDK response."""
    text_parts: list[str] = []
    search_count = 0
    for block in getattr(response, "content", []) or []:
        btype = getattr(block, "type", None)
        if btype == "text":
            text_parts.append(getattr(block, "text", ""))
        elif btype == "web_search_tool_result":
            search_count += 1

    text = "\n".join(text_parts).strip()
    raw_usage = getattr(response, "usage", None)
    usage = GatewayUsage(
        input_tokens=getattr(raw_usage, "input_tokens", 0) if raw_usage else 0,
        output_tokens=getattr(raw_usage, "output_tokens", 0) if raw_usage else 0,
        cache_creation_input_tokens=getattr(raw_usage, "cache_creation_input_tokens", 0) if raw_usage else 0,
        cache_read_input_tokens=getattr(raw_usage, "cache_read_input_tokens", 0) if raw_usage else 0,
        search_count=search_count,
    )
    stop_reason = getattr(response, "stop_reason", "") or ""
    model = getattr(response, "model", "") or ""
    return text, usage, stop_reason, model


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def call(
    client: anthropic.Anthropic,
    *,
    model: str,
    messages: list[dict],
    system: str | None = None,
    tools: list[dict] | None = None,
    max_tokens: int = 2048,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: int = DEFAULT_RETRY_DELAY,
    context_label: str = "",
) -> GatewayResponse:
    """Synchronous messages.create with retry, credit detection, extraction.

    context_label is used only in log messages (typically holding name).
    Raises CreditExhaustedError on credit exhaustion (not retried). Re-raises
    RateLimitError or APIError after max_retries.
    """
    kwargs: dict = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system is not None:
        kwargs["system"] = system
    if tools:
        kwargs["tools"] = tools

    retries = 0
    rate_limit_retries = 0
    api_error_retries = 0
    label = f" [{context_label}]" if context_label else ""

    for attempt in range(1, max_retries + 1):
        try:
            response = client.messages.create(**kwargs)
            text, usage, stop_reason, resp_model = _extract(response)
            _record(usage, resp_model or model, retries,
                    rate_limit_retries, api_error_retries)
            return GatewayResponse(
                text=text,
                model=resp_model,
                usage=usage,
                stop_reason=stop_reason,
                raw=response,
            )

        except anthropic.RateLimitError as e:
            if attempt >= max_retries:
                log.error("Rate limit exceeded%s after %d attempts.",
                          label, max_retries)
                raise
            retry_after = getattr(e, "response", None)
            if retry_after and hasattr(retry_after, "headers"):
                wait = int(retry_after.headers.get(
                    "retry-after", retry_delay * attempt))
            else:
                wait = retry_delay * attempt
            wait = max(wait, DEFAULT_RATE_LIMIT_MIN_WAIT)
            log.warning("Rate limited%s (attempt %d/%d). Waiting %ds...",
                        label, attempt, max_retries, wait)
            retries += 1
            rate_limit_retries += 1
            time.sleep(wait)

        except anthropic.APIError as e:
            if "credit balance is too low" in str(e):
                log.error("API credits exhausted%s. Stopping.", label)
                raise CreditExhaustedError(
                    f"Credit balance too low.{' Last attempted: ' + context_label if context_label else ''}"
                ) from e
            if attempt >= max_retries:
                log.error("API call failed%s after %d attempts: %s",
                          label, max_retries, e)
                raise
            wait = max(retry_delay * attempt, DEFAULT_MIN_RETRY_WAIT)
            log.warning("API error%s (attempt %d/%d): %s. Retrying in %ds...",
                        label, attempt, max_retries, e, wait)
            retries += 1
            api_error_retries += 1
            time.sleep(wait)

    # Defensive: loop exits only via return or raise above.
    raise RuntimeError(f"Gateway call exhausted retries{label}")
