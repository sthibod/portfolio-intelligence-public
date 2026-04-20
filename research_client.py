"""
Research client — handles Claude API calls with web search for holdings research.

Builds prompt contexts and packages responses. All low-level messages.create
calls go through llm_gateway, which owns retry/backoff/credit-detection and
usage accounting.
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import anthropic

import llm_gateway

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Exceptions (re-exported from llm_gateway for backwards compatibility)
# ---------------------------------------------------------------------------
CreditExhaustedError = llm_gateway.CreditExhaustedError


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MODEL = "claude-sonnet-4-6"
SCREENING_MODEL = "claude-haiku-4-5-20251001"
MAX_TOKENS = 8192  # Sonnet 4.6 max; prevents truncated JSON on busy holdings
SCREENING_MAX_TOKENS = 1024
MAX_RETRIES = 5
RETRY_DELAY = 30  # seconds (initial backoff)
MAX_SEARCH_USES = 5
SCREENING_MAX_SEARCHES = 3
PARALLEL_MAX_WORKERS = 10  # sync fallback when batch misses its deadline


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
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
    max_searches: int = MAX_SEARCH_USES,
) -> RawResponse:
    """
    Call Claude API with web search for a single holding.

    Returns a RawResponse. If no material developments, the no_material flag is set.
    Raises on unrecoverable API errors after retries.
    """
    start_time = time.time()

    response = llm_gateway.call(
        client,
        model=model,
        max_tokens=max_tokens,
        system=system_prompt,
        tools=[llm_gateway.web_search_tool(max_searches)],
        messages=[{"role": "user", "content": user_prompt}],
        max_retries=MAX_RETRIES,
        retry_delay=RETRY_DELAY,
        context_label=holding_name,
    )

    duration = time.time() - start_time
    no_material = (
        not response.text or "NO MATERIAL DEVELOPMENTS" in response.text.upper()
    )
    return RawResponse(
        text=response.text,
        model=response.model,
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        duration_seconds=round(duration, 2),
        no_material=no_material,
        search_count=response.usage.search_count,
        cache_creation_input_tokens=response.usage.cache_creation_input_tokens,
        cache_read_input_tokens=response.usage.cache_read_input_tokens,
    )


def run_parallel_research(
    client: anthropic.Anthropic,
    system_prompt: str,
    requests: list[dict],
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
    max_searches: int = MAX_SEARCH_USES,
    max_workers: int = PARALLEL_MAX_WORKERS,
) -> dict[str, "RawResponse | str"]:
    """Synchronous parallel fallback for batch research.

    Mirrors the return shape of batch_client.collect_batch_results so callers
    can treat the two paths identically. Each request runs through the normal
    llm_gateway path (with retries, credit-detection, etc.). Per-holding
    exceptions are captured as error strings rather than failing the whole run.
    """
    if not requests:
        return {}

    log.info(
        "PARALLEL FALLBACK: running %d research calls with %d worker threads.",
        len(requests), max_workers,
    )
    start = time.time()
    results: dict[str, RawResponse | str] = {}

    def _run_one(req: dict):
        cid = req["custom_id"]
        try:
            resp = query_holding(
                client,
                system_prompt=system_prompt,
                user_prompt=req["user_prompt"],
                holding_name=cid,
                model=model,
                max_tokens=max_tokens,
                max_searches=max_searches,
            )
            return cid, resp
        except CreditExhaustedError:
            raise  # propagate — aborts the whole run, as in sync path
        except Exception as exc:
            log.error("[PARALLEL] %s failed: %s", cid, exc)
            return cid, f"ParallelFallbackError: {exc}"

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_run_one, req) for req in requests]
        for fut in as_completed(futures):
            cid, value = fut.result()
            results[cid] = value

    log.info(
        "PARALLEL FALLBACK complete: %d results in %.1fs",
        len(results), time.time() - start,
    )
    return results


def summarize_for_memory(
    client: anthropic.Anthropic, holding_name: str, response_text: str,
    model: str = MODEL,
) -> list[str]:
    """
    Use Claude to distill a holding's report into short one-line memory items.
    Used for the legacy prompt-level memory system.
    """
    try:
        from prompt_loader import load_prompt
        prompt_text = load_prompt("memory_summarization").format(
            holding_name=holding_name, response_text=response_text
        )
        response = llm_gateway.call(
            client,
            model=model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt_text}],
            context_label=f"memory-summarize:{holding_name}",
        )
        items = [line.strip() for line in response.text.split("\n") if line.strip()]
        return items
    except Exception as e:
        log.warning("Memory summarization failed for %s: %s", holding_name, e)
        return []


# ---------------------------------------------------------------------------
# Screening (Haiku fast-pass)
# ---------------------------------------------------------------------------
@dataclass
class ScreeningResult:
    """Result of a Haiku screening pass for a single holding."""

    holding_name: str
    has_material: bool
    summary: str  # one-line summary of findings (or reason for no-material)
    input_tokens: int = 0
    output_tokens: int = 0
    search_count: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


def screen_holding(
    client: anthropic.Anthropic,
    screening_prompt: str,
    holding_name: str,
    model: str = SCREENING_MODEL,
) -> ScreeningResult:
    """Fast screening pass using Haiku to check if a holding has material developments.

    Returns a ScreeningResult with has_material=True/False and a brief summary.
    """
    response = llm_gateway.call(
        client,
        model=model,
        max_tokens=SCREENING_MAX_TOKENS,
        messages=[{"role": "user", "content": screening_prompt}],
        tools=[llm_gateway.web_search_tool(SCREENING_MAX_SEARCHES)],
        max_retries=MAX_RETRIES,
        retry_delay=RETRY_DELAY,
        context_label=f"screen:{holding_name}",
    )

    # Parse YES/NO — scan lines for the first that starts with YES or NO
    # (web search responses may have preamble text before the verdict)
    text = response.text
    lines = text.split("\n")
    has_material = False
    verdict_idx = 0
    for idx, line in enumerate(lines):
        stripped = line.strip().upper()
        if stripped.startswith("YES"):
            has_material = True
            verdict_idx = idx
            break
        elif stripped.startswith("NO"):
            has_material = False
            verdict_idx = idx
            break

    summary = "\n".join(lines[verdict_idx + 1:]).strip() if verdict_idx < len(lines) - 1 else text

    return ScreeningResult(
        holding_name=holding_name,
        has_material=has_material,
        summary=summary,
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        search_count=response.usage.search_count,
        cache_creation_input_tokens=response.usage.cache_creation_input_tokens,
        cache_read_input_tokens=response.usage.cache_read_input_tokens,
    )


# ---------------------------------------------------------------------------
# Portfolio synthesis (single Sonnet call, no web search)
# ---------------------------------------------------------------------------
@dataclass
class SynthesisResult:
    """Result of a cross-portfolio synthesis call."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0


def generate_synthesis(
    client: anthropic.Anthropic,
    synthesis_prompt: str,
    model: str = MODEL,
) -> SynthesisResult:
    """Generate cross-portfolio synthesis from selected events.

    Single Sonnet call with no web search — purely analytical.
    Returns markdown text identifying portfolio-level connections.
    """
    try:
        response = llm_gateway.call(
            client,
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": synthesis_prompt}],
            context_label="synthesis",
        )
        return SynthesisResult(
            text=response.text,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
    except Exception as e:
        log.warning("Portfolio synthesis failed: %s", e)
        return SynthesisResult(text="", input_tokens=0, output_tokens=0)
