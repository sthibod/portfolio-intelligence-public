"""
Batch research client — uses Anthropic Message Batches API for bulk holdings research.

Submits all holdings as a single batch, polls for completion, and returns
results keyed by holding_id. 50% cheaper than synchronous calls and avoids
529 overload errors by using dedicated batch infrastructure.
"""

import logging
import time

import anthropic

from research_client import MODEL, MAX_TOKENS, MAX_SEARCH_USES, RawResponse

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
BATCH_POLL_INTERVAL = 30  # seconds between status checks
BATCH_MAX_WAIT = 2700     # 45 min — cut over to synchronous fallback past this


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class BatchTimeoutError(Exception):
    """Raised when a batch has not ended within the polling deadline."""
    def __init__(self, batch_id: str, elapsed: int, status: str):
        self.batch_id = batch_id
        self.elapsed = elapsed
        self.status = status
        super().__init__(
            f"Batch {batch_id} still {status} after {elapsed}s"
        )


def submit_research_batch(
    client: anthropic.Anthropic,
    system_prompt: str,
    requests: list[dict],
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
    max_searches: int = MAX_SEARCH_USES,
) -> str:
    """
    Submit a batch of holdings research requests.

    Each item in *requests* must have:
        - custom_id: str (holding_id)
        - user_prompt: str

    Returns the batch ID.
    """
    batch_requests = []
    for req in requests:
        batch_requests.append({
            "custom_id": req["custom_id"],
            "params": {
                "model": model,
                "max_tokens": max_tokens,
                "system": system_prompt,
                "tools": [
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                        "max_uses": max_searches,
                    }
                ],
                "messages": [{"role": "user", "content": req["user_prompt"]}],
            },
        })

    log.info("Submitting batch of %d research requests...", len(batch_requests))
    batch = client.messages.batches.create(requests=batch_requests)
    log.info("Batch created: %s (status: %s)", batch.id, batch.processing_status)
    return batch.id


def poll_batch(
    client: anthropic.Anthropic,
    batch_id: str,
    poll_interval: int = BATCH_POLL_INTERVAL,
    max_wait: int = BATCH_MAX_WAIT,
):
    """
    Poll a batch until it reaches 'ended' status.

    Returns the final batch object. Raises RuntimeError if max_wait exceeded.
    """
    elapsed = 0
    last_counts = None

    while elapsed < max_wait:
        batch = client.messages.batches.retrieve(batch_id)

        counts = batch.request_counts
        counts_str = (
            f"succeeded={counts.succeeded} processing={counts.processing} "
            f"errored={counts.errored} expired={counts.expired} "
            f"canceled={counts.canceled}"
        )

        # Only log when counts change
        if counts != last_counts:
            log.info("Batch %s: %s [%s]", batch_id[:16], batch.processing_status, counts_str)
            last_counts = counts

        if batch.processing_status == "ended":
            log.info(
                "Batch complete: %d succeeded, %d errored, %d expired.",
                counts.succeeded, counts.errored, counts.expired,
            )
            return batch

        time.sleep(poll_interval)
        elapsed += poll_interval

    raise BatchTimeoutError(
        batch_id=batch_id,
        elapsed=elapsed,
        status=batch.processing_status,
    )


def collect_batch_results(
    client: anthropic.Anthropic,
    batch_id: str,
) -> dict[str, RawResponse | str]:
    """
    Retrieve results from a completed batch.

    Returns a dict keyed by custom_id (holding_id).
    Values are RawResponse on success, or an error string on failure.
    """
    results = {}

    for result in client.messages.batches.results(batch_id):
        cid = result.custom_id

        if result.result.type == "succeeded":
            message = result.result.message
            text_parts = []
            search_count = 0
            for block in message.content:
                if hasattr(block, "text"):
                    text_parts.append(block.text)
                elif getattr(block, "type", None) == "web_search_tool_result":
                    search_count += 1
            text = "\n".join(text_parts).strip()

            usage = message.usage
            no_material = not text or "NO MATERIAL DEVELOPMENTS" in text.upper()

            results[cid] = RawResponse(
                text=text,
                model=message.model,
                input_tokens=getattr(usage, "input_tokens", 0),
                output_tokens=getattr(usage, "output_tokens", 0),
                duration_seconds=0.0,  # not meaningful for batch
                no_material=no_material,
                search_count=search_count,
                cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", 0),
                cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", 0),
            )

        elif result.result.type == "errored":
            error_msg = "Unknown batch error"
            if hasattr(result.result, "error") and result.result.error:
                error_msg = getattr(
                    result.result.error, "message",
                    str(result.result.error),
                )
            results[cid] = f"BatchError: {error_msg}"

        elif result.result.type == "expired":
            results[cid] = "BatchExpired: request expired before processing"

        elif result.result.type == "canceled":
            results[cid] = "BatchCanceled: request was canceled"

        else:
            results[cid] = f"BatchUnknown: {result.result.type}"

    return results


def run_research_batch(
    client: anthropic.Anthropic,
    system_prompt: str,
    requests: list[dict],
    poll_interval: int = BATCH_POLL_INTERVAL,
    max_wait: int = BATCH_MAX_WAIT,
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
    max_searches: int = MAX_SEARCH_USES,
    allow_sync_fallback: bool = True,
) -> dict[str, RawResponse | str]:
    """
    End-to-end: submit batch, poll, return results.

    If the batch has not ended within *max_wait* seconds and
    *allow_sync_fallback* is True, the batch is cancelled and the same
    requests are executed synchronously (in parallel threads) so the run
    still finishes within the GitHub Actions job window.
    """
    batch_id = submit_research_batch(
        client, system_prompt, requests,
        model=model, max_tokens=max_tokens, max_searches=max_searches,
    )
    try:
        poll_batch(client, batch_id, poll_interval, max_wait)
    except BatchTimeoutError as exc:
        if not allow_sync_fallback:
            raise
        log.warning(
            "Batch %s did not end within %ds (status=%s). "
            "Cancelling and falling back to synchronous parallel execution.",
            exc.batch_id, exc.elapsed, exc.status,
        )
        try:
            client.messages.batches.cancel(batch_id)
        except Exception as cancel_err:
            log.warning("Batch cancel failed (continuing with fallback): %s", cancel_err)

        from research_client import run_parallel_research
        return run_parallel_research(
            client, system_prompt, requests,
            model=model, max_tokens=max_tokens, max_searches=max_searches,
        )
    return collect_batch_results(client, batch_id)
