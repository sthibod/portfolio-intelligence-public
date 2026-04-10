"""
Research client — handles Claude API calls with web search for holdings research.

Extracted from weekly_memo.py. Manages retry logic, rate limiting, and raw
response extraction. Does not build prompts (that's query_builder.py).
"""

import logging
import time
from dataclasses import dataclass

import anthropic

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class CreditExhaustedError(Exception):
    """Raised when the Anthropic API credit balance is too low to continue."""
    pass


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 8192  # Sonnet 4.6 max; prevents truncated JSON on busy holdings
MAX_RETRIES = 5
RETRY_DELAY = 30  # seconds (initial backoff)
MAX_SEARCH_USES = 5


# ---------------------------------------------------------------------------
# Response container
# ---------------------------------------------------------------------------
@dataclass
class RawResponse:
    """Container for a raw Claude API response."""

    text: str
    model: str
    input_tokens: int
    output_tokens: int
    duration_seconds: float
    no_material: bool  # True if response signals no material developments
    search_count: int = 0  # Number of web searches executed
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------
def query_holding(
    client: anthropic.Anthropic,
    system_prompt: str,
    user_prompt: str,
    holding_name: str,
) -> RawResponse:
    """
    Call Claude API with web search for a single holding.

    Returns a RawResponse. If no material developments, the no_material flag is set.
    Raises on unrecoverable API errors after retries.
    """
    start_time = time.time()

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.messages.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                system=system_prompt,
                tools=[
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                        "max_uses": MAX_SEARCH_USES,
                    }
                ],
                messages=[{"role": "user", "content": user_prompt}],
            )

            # Extract text blocks and count web searches
            text_parts = []
            search_count = 0
            for block in response.content:
                if block.type == "text":
                    text_parts.append(block.text)
                elif block.type == "web_search_tool_result":
                    search_count += 1
            result = "\n".join(text_parts).strip()

            duration = time.time() - start_time
            usage = response.usage

            no_material = (
                not result or "NO MATERIAL DEVELOPMENTS" in result.upper()
            )

            return RawResponse(
                text=result,
                model=response.model,
                input_tokens=getattr(usage, "input_tokens", 0),
                output_tokens=getattr(usage, "output_tokens", 0),
                duration_seconds=round(duration, 2),
                no_material=no_material,
                search_count=search_count,
                cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", 0),
                cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", 0),
            )

        except anthropic.RateLimitError as e:
            if attempt < MAX_RETRIES:
                retry_after = getattr(e, "response", None)
                if retry_after and hasattr(retry_after, "headers"):
                    wait = int(
                        retry_after.headers.get(
                            "retry-after", RETRY_DELAY * attempt
                        )
                    )
                else:
                    wait = RETRY_DELAY * attempt
                wait = max(wait, 60)
                log.warning(
                    "Rate limited on %s (attempt %d/%d). Waiting %ds...",
                    holding_name,
                    attempt,
                    MAX_RETRIES,
                    wait,
                )
                time.sleep(wait)
            else:
                log.error(
                    "Rate limit exceeded for %s after %d attempts.",
                    holding_name,
                    MAX_RETRIES,
                )
                raise

        except anthropic.APIError as e:
            # Detect credit exhaustion — no point retrying or continuing
            if "credit balance is too low" in str(e):
                log.error(
                    "API credits exhausted at %s. Stopping pipeline.",
                    holding_name,
                )
                raise CreditExhaustedError(
                    f"Credit balance too low. Last attempted: {holding_name}"
                ) from e

            if attempt < MAX_RETRIES:
                wait = RETRY_DELAY * attempt
                log.warning(
                    "API error on %s (attempt %d/%d): %s. Retrying in %ds...",
                    holding_name,
                    attempt,
                    MAX_RETRIES,
                    e,
                    wait,
                )
                time.sleep(wait)
            else:
                log.error(
                    "API call failed for %s after %d attempts: %s",
                    holding_name,
                    MAX_RETRIES,
                    e,
                )
                raise

    # Should not reach here, but satisfy type checker
    raise RuntimeError(f"Exhausted retries for {holding_name}")


def summarize_for_memory(
    client: anthropic.Anthropic, holding_name: str, response_text: str
) -> list[str]:
    """
    Use Claude to distill a holding's report into short one-line memory items.
    Used for the legacy prompt-level memory system.
    """
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=1024,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Summarize the following investment briefing for '{holding_name}' "
                        f"into a flat list of one-line items. Each item should capture one "
                        f"distinct development or fact reported, in under 120 characters. "
                        f"Return ONLY the list, one item per line, no numbering or bullets."
                        f"\n\n{response_text}"
                    ),
                }
            ],
        )
        text = ""
        for block in response.content:
            if block.type == "text":
                text += block.text
        items = [line.strip() for line in text.strip().split("\n") if line.strip()]
        return items
    except Exception as e:
        log.warning("Memory summarization failed for %s: %s", holding_name, e)
        return []
