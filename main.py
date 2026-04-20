#!/usr/bin/env python3
"""
Holdings-Driven Portfolio Intelligence Pipeline

New primary entrypoint. Reads portfolio holdings config, validates schema,
routes search strategy per holding, extracts structured events alongside
markdown, applies event-aware dedup, and renders memos.

Preserves existing memo output format while adding structured event layer
and improved observability.
"""

import argparse
import json
import logging
import os
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime

import anthropic

import llm_gateway
import run_manifest as rm

# Pipeline modules
from config_loader import (
    HoldingConfig,
    load_portfolio,
    flatten_by_asset_type,
    find_holdings,
    ASSET_TYPE_LABELS,
)
from query_builder import build_prompt, build_agent_system_prompt, build_screening_prompt, build_synthesis_prompt, get_search_category_names, SYSTEM_PROMPT
from research_client import (
    query_holding,
    screen_holding,
    generate_synthesis,
    summarize_for_memory,
    RawResponse,
    ScreeningResult,
    SynthesisResult,
    CreditExhaustedError,
    SCREENING_MODEL,
)
from research_agent import research_holding, AgentBudget, AgentResult
from batch_client import run_research_batch
from event_parser import parse_response, StructuredEvent
from memory_manager import (
    classify_event,
    compute_story_key,
    compute_fingerprint,
    update_event_memory,
    get_prior_items,
    update_legacy_memory,
    get_active_triggers,
    get_all_pending_triggers,
    add_watch_triggers,
    resolve_triggers,
    match_triggers_to_events,
    get_event_context_for_agent,
)
from run_memory import RunMemory, MemoryPaths, filter_triggers_for_memo
from event_selector import select_events, SelectionThresholds
from memo_renderer import (
    HoldingResult,
    compile_team_memo,
    compile_executive_summary,
)
from delivery import send_memos, archive_memos, save_pdfs, generate_run_report
from action_feedback import (
    collect_action_items,
    merge_feedback,
    get_suppressed_keys,
    get_notes_by_holding,
    generate_action_xlsx,
    read_action_xlsx,
)

def _event_cls_key(event: StructuredEvent) -> str:
    """Compute the classification/lookup key for an event — story_key if anchor
    fields are present, otherwise fall back to title for legacy compat."""
    if event.story_anchor:
        return compute_story_key(
            event.holding_id, event.event_type,
            event.story_anchor, event.period_key,
        )
    return event.title


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# Suppress debug noise from HTTP libs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
INTER_CALL_DELAY = 5  # seconds between holdings
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORTFOLIO_FILE = os.path.join(BASE_DIR, "portfolio_combined.json")
LEGACY_MEMORY_FILE = os.path.join(BASE_DIR, "memo_memory.json")
EVENT_MEMORY_FILE = os.path.join(BASE_DIR, "event_memory.json")
WATCH_TRIGGERS_FILE = os.path.join(BASE_DIR, "watch_triggers.json")
ACTION_FEEDBACK_FILE = os.path.join(BASE_DIR, "action_feedback.json")
ACTION_XLSX_FILE = os.path.join(BASE_DIR, "action_items.xlsx")
ARCHIVE_DIR = os.path.join(BASE_DIR, "archive")
RUNS_DIR = os.path.join(BASE_DIR, "runs")


# ---------------------------------------------------------------------------
# Per-holding run log
# ---------------------------------------------------------------------------
@dataclass
class HoldingRunLog:
    holding_id: str
    holding_name: str
    start_time: str = ""
    end_time: str = ""
    search_strategy: str = ""
    raw_response_success: bool = False
    no_material: bool = False
    candidate_event_count: int = 0
    selected_event_count: int = 0
    memory_dedup_decisions: dict = field(default_factory=dict)
    omitted_reason: str | None = None
    error: str | None = None
    duration_seconds: float = 0.0
    # Token usage — triage pass
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    search_count: int = 0
    # Token usage — agent pass (0 if no agent ran for this holding)
    agent_input_tokens: int = 0
    agent_output_tokens: int = 0
    agent_cache_creation_input_tokens: int = 0
    agent_cache_read_input_tokens: int = 0
    agent_turns: int = 0
    agent_searches: int = 0
    agent_terminated_by: str = ""
    # Token usage — screening pass (0 if screening skipped)
    screening_input_tokens: int = 0
    screening_output_tokens: int = 0
    screening_searches: int = 0
    screened_material: bool | None = None  # None if screening was skipped


# ---------------------------------------------------------------------------
# Run artifact management
# ---------------------------------------------------------------------------
def create_run_dir(base: str) -> str:
    """Create a timestamped run directory and return its path."""
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    run_dir = os.path.join(base, timestamp)
    os.makedirs(os.path.join(run_dir, "raw_responses"), exist_ok=True)
    os.makedirs(os.path.join(run_dir, "parsed_events"), exist_ok=True)
    return run_dir


def save_run_config(run_dir: str, args, total_holdings: int, thresholds: SelectionThresholds):
    """Save run configuration snapshot."""
    config = {
        "run_date": datetime.now().isoformat(),
        "total_holdings": total_holdings,
        "test_mode": getattr(args, "test", False),
        "single_holding": getattr(args, "holding", None),
        "dry_run": getattr(args, "dry_run", False),
        "thresholds": {
            "min_materiality": thresholds.min_materiality,
            "min_confidence": thresholds.min_confidence,
            "suppress_duplicates": thresholds.suppress_duplicates,
        },
    }
    with open(os.path.join(run_dir, "run_config.json"), "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


def estimate_token_cost(
    input_tokens: int,
    output_tokens: int,
    cache_create_tokens: int = 0,
    cache_read_tokens: int = 0,
    search_count: int = 0,
) -> float:
    """Estimate USD cost from token counts using Claude Sonnet 4.6 pricing.

    Pricing:
        Base input:   $3.00 / M tokens
        Cache write:  $3.75 / M tokens (25% surcharge on base)
        Cache read:   $0.30 / M tokens (90% discount on base)
        Output:       $15.00 / M tokens
        Web search:   $10.00 / 1,000 searches ($0.01 each)

    input_tokens is the total including cache hits/misses. Cache tokens are
    a subset, so we compute the cost adjustment rather than adding on top.
    """
    input_cost = input_tokens * 3.0 / 1_000_000
    output_cost = output_tokens * 15.0 / 1_000_000
    cache_create_delta = cache_create_tokens * (3.75 - 3.0) / 1_000_000
    cache_read_delta = cache_read_tokens * (0.30 - 3.0) / 1_000_000
    search_cost = search_count * 0.01
    return input_cost + output_cost + cache_create_delta + cache_read_delta + search_cost


def parse_with_format_retry(
    client,
    system_prompt: str,
    user_prompt: str,
    holding_name: str,
    holding_id: str,
    raw_text: str,
):
    """Parse a raw response; if JSON is malformed or not a list, issue one
    format-repair retry via a fresh sync call and re-parse.

    Returns (parsed, retry_raw_response_or_None). When retry_raw_response is
    not None, callers should replace the raw artifact with its text and
    accumulate its token usage on the run log.
    """
    parsed = parse_response(raw_text, holding_id)
    if not parsed.needs_retry or parsed.no_material:
        return parsed, None

    log.info("  JSON parse failed — retrying with format reminder")
    retry_prompt = (
        user_prompt
        + "\n\nIMPORTANT: Your previous response did not contain a valid "
        "```json block with a JSON array. You MUST respond with a fenced "
        "```json array of events (use [] if none) followed by markdown."
    )
    try:
        retry_response = query_holding(client, system_prompt, retry_prompt, holding_name)
    except Exception as e:
        log.warning("  Retry call failed: %s — keeping original parse", e)
        return parsed, None

    retry_parsed = parse_response(retry_response.text, holding_id)
    if retry_parsed.events or not retry_parsed.needs_retry:
        return retry_parsed, retry_response
    return parsed, None


def save_run_summary(
    run_dir: str,
    holding_logs: list[HoldingRunLog],
    duration: float,
    max_run_cost: float = 80.0,
    credit_exhausted: bool = False,
    agent_candidates_skipped: int = 0,
) -> dict:
    """Save structured run summary. Returns the summary dict for report generation."""
    processed = [h for h in holding_logs if h.error is None]
    failed = [h for h in holding_logs if h.error is not None]
    with_updates = [h for h in processed if not h.no_material and h.selected_event_count > 0]

    total_events = sum(h.candidate_event_count for h in processed)
    selected_events = sum(h.selected_event_count for h in processed)

    # Token aggregates — screening (Haiku fast-pass)
    screening_input = sum(h.screening_input_tokens for h in holding_logs)
    screening_output = sum(h.screening_output_tokens for h in holding_logs)
    screening_searches = sum(h.screening_searches for h in holding_logs)
    screened_material = sum(1 for h in holding_logs if h.screened_material is True)
    screened_skip = sum(1 for h in holding_logs if h.screened_material is False)

    # Token aggregates — triage (Sonnet research)
    triage_input = sum(h.input_tokens for h in holding_logs)
    triage_output = sum(h.output_tokens for h in holding_logs)
    triage_cache_create = sum(h.cache_creation_input_tokens for h in holding_logs)
    triage_cache_read = sum(h.cache_read_input_tokens for h in holding_logs)
    triage_searches = sum(h.search_count for h in holding_logs)

    agent_input = sum(h.agent_input_tokens for h in holding_logs)
    agent_output = sum(h.agent_output_tokens for h in holding_logs)
    agent_cache_create = sum(h.agent_cache_creation_input_tokens for h in holding_logs)
    agent_cache_read = sum(h.agent_cache_read_input_tokens for h in holding_logs)
    agent_searches = sum(h.agent_searches for h in holding_logs)

    total_tokens = triage_input + triage_output + agent_input + agent_output + screening_input + screening_output
    total_searches = triage_searches + agent_searches + screening_searches

    # Cost estimate — Sonnet (triage + agent) via shared helper
    sonnet_input = triage_input + agent_input
    sonnet_output = triage_output + agent_output
    sonnet_cache_create = triage_cache_create + agent_cache_create
    sonnet_cache_read = triage_cache_read + agent_cache_read
    sonnet_searches = triage_searches + agent_searches
    sonnet_cost = estimate_token_cost(
        sonnet_input, sonnet_output, sonnet_cache_create, sonnet_cache_read, sonnet_searches
    )

    # Cost estimate — Haiku screening (different pricing: $0.80/$4.00 per 1M)
    screening_cost = (
        screening_input * 0.80 / 1_000_000
        + screening_output * 4.0 / 1_000_000
        + screening_searches * 0.01
    )

    estimated_cost = sonnet_cost + screening_cost
    budget_used_pct = (estimated_cost / max_run_cost * 100) if max_run_cost > 0 else 0

    # Dedup aggregates
    dedup_totals = {"new": 0, "duplicate": 0, "update": 0, "escalation": 0}
    for h in holding_logs:
        for k, v in h.memory_dedup_decisions.items():
            dedup_totals[k] = dedup_totals.get(k, 0) + v

    summary = {
        "run_date": datetime.now().isoformat(),
        "total_holdings": len(holding_logs),
        "processed": len(processed),
        "with_updates": len(with_updates),
        "no_material": len([h for h in processed if h.no_material]),
        "failed": len(failed),
        "failed_holdings": [h.holding_id for h in failed],
        "duration_seconds": round(duration, 2),
        "events_total": total_events,
        "events_selected": selected_events,
        "events_suppressed": total_events - selected_events,
        "dedup_totals": dedup_totals,
        # Screening stats
        "screening_input_tokens": screening_input,
        "screening_output_tokens": screening_output,
        "screening_searches": screening_searches,
        "screening_cost_usd": round(screening_cost, 4),
        "screened_material": screened_material,
        "screened_skipped": screened_skip,
        # Token & cost tracking
        "triage_input_tokens": triage_input,
        "triage_output_tokens": triage_output,
        "triage_cache_creation_tokens": triage_cache_create,
        "triage_cache_read_tokens": triage_cache_read,
        "triage_searches": triage_searches,
        "agent_input_tokens": agent_input,
        "agent_output_tokens": agent_output,
        "agent_cache_creation_tokens": agent_cache_create,
        "agent_cache_read_tokens": agent_cache_read,
        "agent_searches": agent_searches,
        "total_tokens": total_tokens,
        "total_searches": total_searches,
        "estimated_cost_usd": round(estimated_cost, 2),
        "search_cost_usd": round(total_searches * 0.01, 2),
        "max_run_cost_usd": max_run_cost,
        "budget_used_pct": round(budget_used_pct, 1),
        "credit_exhausted": credit_exhausted,
        "agent_candidates_skipped": agent_candidates_skipped,
        "holding_logs": [
            {
                "holding_id": h.holding_id,
                "holding_name": h.holding_name,
                "search_strategy": h.search_strategy,
                "success": h.error is None,
                "no_material": h.no_material,
                "candidate_events": h.candidate_event_count,
                "selected_events": h.selected_event_count,
                "dedup_decisions": h.memory_dedup_decisions,
                "error": h.error,
                "duration_seconds": h.duration_seconds,
                "screened_material": h.screened_material,
                "screening_input_tokens": h.screening_input_tokens,
                "screening_output_tokens": h.screening_output_tokens,
                "screening_searches": h.screening_searches,
                "input_tokens": h.input_tokens,
                "output_tokens": h.output_tokens,
                "cache_creation_input_tokens": h.cache_creation_input_tokens,
                "cache_read_input_tokens": h.cache_read_input_tokens,
                "search_count": h.search_count,
                "agent_input_tokens": h.agent_input_tokens,
                "agent_output_tokens": h.agent_output_tokens,
                "agent_cache_creation_input_tokens": h.agent_cache_creation_input_tokens,
                "agent_cache_read_input_tokens": h.agent_cache_read_input_tokens,
                "agent_turns": h.agent_turns,
                "agent_searches": h.agent_searches,
                "agent_terminated_by": h.agent_terminated_by,
            }
            for h in holding_logs
        ],
    }

    with open(os.path.join(run_dir, "run_log.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    # Console summary
    log.info("=" * 60)
    log.info("RUN SUMMARY")
    log.info("  Total holdings: %d", len(holding_logs))
    log.info("  Processed:      %d", len(processed))
    log.info("  With updates:   %d", len(with_updates))
    log.info("  No material:    %d", len([h for h in processed if h.no_material]))
    log.info("  Failed:         %d", len(failed))
    if screened_material or screened_skip:
        log.info("  Screening:      %d material, %d skipped", screened_material, screened_skip)
    log.info("  Events found:   %d", total_events)
    log.info("  Events selected:%d", selected_events)
    log.info("  Duration:       %.1fs", duration)
    if screening_input or screening_output:
        log.info("  Tokens (screen): %dK in / %dK out ($%.4f)", screening_input // 1000, screening_output // 1000, screening_cost)
    log.info("  Tokens (triage): %dK in / %dK out", triage_input // 1000, triage_output // 1000)
    log.info("  Tokens (agent):  %dK in / %dK out", agent_input // 1000, agent_output // 1000)
    log.info("  Web searches:    %d (screen: %d, triage: %d, agent: %d)", total_searches, screening_searches, triage_searches, agent_searches)
    log.info("  Est. cost:       $%.2f (%.1f%% of $%.0f budget)", estimated_cost, budget_used_pct, max_run_cost)
    log.info("    Sonnet:        $%.2f  |  Screening: $%.4f", sonnet_cost, screening_cost)
    if failed:
        log.warning("  Failed holdings: %s", ", ".join(h.holding_id for h in failed))
    if credit_exhausted:
        log.warning("  CREDIT EXHAUSTION: Some holdings were skipped.")
    log.info("=" * 60)

    return summary


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Holdings-Driven Portfolio Intelligence Pipeline"
    )
    parser.add_argument(
        "--test", action="store_true", help="Process first 3 holdings only"
    )
    parser.add_argument(
        "--holding", type=str, help="Process a single holding by name"
    )
    parser.add_argument(
        "--no-email", action="store_true", help="Skip email delivery"
    )
    parser.add_argument("--output", type=str, help="Save team memo to file")
    parser.add_argument(
        "--no-memory", action="store_true", help="Skip memory loading/saving"
    )
    parser.add_argument(
        "--reset-memory", action="store_true", help="Clear memory before run"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Full pipeline but skip email and memory updates",
    )
    parser.add_argument(
        "--skip-validation",
        action="store_true",
        help="Skip schema validation",
    )
    parser.add_argument(
        "--run-dir", type=str, help="Override run artifact directory"
    )
    parser.add_argument(
        "--resume",
        type=str,
        metavar="RUN_DIR",
        help="Resume a previous run — skip holdings that already have raw responses in the given run directory",
    )
    parser.add_argument(
        "--recency-days",
        type=int,
        default=None,
        help="Override lookback window (days) for all holdings",
    )
    parser.add_argument(
        "--holdings",
        type=str,
        help="Comma-separated holding names/IDs to process (substring match each)",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Use Message Batches API for primary research (50%% cheaper, avoids 529s)",
    )
    parser.add_argument(
        "--no-agent",
        action="store_true",
        help="Skip agent deep-dive phase (run pipeline exactly as before)",
    )
    parser.add_argument(
        "--compare-mode",
        action="store_true",
        help="Run both single-shot and agent, save both outputs side-by-side for comparison",
    )
    parser.add_argument(
        "--max-run-cost",
        type=float,
        default=None,
        help="Max run cost in USD (overrides MAX_RUN_COST_USD env var, default: 80)",
    )
    parser.add_argument(
        "--no-screening",
        action="store_true",
        help="Skip Haiku screening phase — use Sonnet for all holdings directly",
    )
    parser.add_argument(
        "--no-synthesis",
        action="store_true",
        help="Skip cross-portfolio synthesis in executive summary",
    )
    args = parser.parse_args()

    # Load env
    try:
        from dotenv import load_dotenv

        load_dotenv(override=True)
    except ImportError:
        pass

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        log.error("ANTHROPIC_API_KEY not set.")
        sys.exit(1)

    smtp_password = os.environ.get("SMTP_PASSWORD")
    recipients_str = os.environ.get("MEMO_RECIPIENTS", "")
    from_email = os.environ.get("MEMO_FROM_EMAIL", "")

    if not args.no_email and not args.dry_run:
        if not smtp_password or not recipients_str or not from_email:
            log.warning(
                "Email config incomplete (missing SMTP_PASSWORD, MEMO_RECIPIENTS, "
                "or MEMO_FROM_EMAIL). Email delivery will be skipped this run."
            )
            args.no_email = True

    recipients = [r.strip() for r in recipients_str.split(",") if r.strip()]

    # -----------------------------------------------------------------------
    # Phase 1: Load + validate + normalize portfolio
    # -----------------------------------------------------------------------
    log.info("Loading portfolio from %s", PORTFOLIO_FILE)
    portfolio, configs = load_portfolio(
        PORTFOLIO_FILE, skip_validation=args.skip_validation
    )
    configs = flatten_by_asset_type(configs)
    total_holdings = len(configs)

    # Filter by CLI args
    if args.holding:
        matches = find_holdings(configs, args.holding)
        if not matches:
            log.error("No holding found matching '%s'.", args.holding)
            sys.exit(1)
        configs = matches
        log.info("Filtered to %d holding(s) matching '%s'.", len(matches), args.holding)
    elif args.holdings:
        queries = [q.strip() for q in args.holdings.split(",") if q.strip()]
        combined = []
        for q in queries:
            combined.extend(find_holdings(configs, q))
        # Deduplicate preserving order
        seen: set[str] = set()
        configs = [
            c for c in combined
            if c.holding_id not in seen and not seen.add(c.holding_id)
        ]
        if not configs:
            log.error("No holdings found matching any of: %s", ", ".join(queries))
            sys.exit(1)
        log.info("Filtered to %d holding(s) from %d queries.", len(configs), len(queries))
    elif args.test:
        configs = configs[:3]
        log.info("Test mode: processing first 3 holdings only.")

    # Override recency days if specified
    if args.recency_days is not None:
        for c in configs:
            c.recency_days = args.recency_days
        log.info("Overriding lookback window to %d days for all holdings.", args.recency_days)

    # -----------------------------------------------------------------------
    # Phase 2: Load memory systems
    # -----------------------------------------------------------------------
    read_memory = not args.no_memory
    write_memory = not args.no_memory and not args.dry_run
    use_memory = read_memory  # back-compat alias for read paths

    if args.reset_memory:
        for path in [LEGACY_MEMORY_FILE, EVENT_MEMORY_FILE, WATCH_TRIGGERS_FILE]:
            if os.path.exists(path):
                os.remove(path)
                log.info("Cleared memory file: %s", path)

    memory_paths = MemoryPaths(
        event_memory=EVENT_MEMORY_FILE,
        legacy_memory=LEGACY_MEMORY_FILE,
        watch_triggers=WATCH_TRIGGERS_FILE,
        action_feedback=ACTION_FEEDBACK_FILE,
    )
    if use_memory:
        run_memory = RunMemory.load(memory_paths, runs_dir=RUNS_DIR)
        if run_memory.recovered_from:
            log.info(
                "Auto-recovered staged memory from a prior run: %s",
                run_memory.recovered_from,
            )
    else:
        run_memory = RunMemory.empty(memory_paths)

    # Expose working copies as local names so existing update_* helper calls
    # (which mutate these dicts in place) keep working unchanged.
    event_memory = run_memory.event_memory
    legacy_memory = run_memory.legacy_memory
    watch_triggers = run_memory.watch_triggers
    action_feedback = run_memory.action_feedback

    # If user has edited the xlsx, merge their feedback back
    if write_memory and os.path.exists(ACTION_XLSX_FILE):
        user_edits = read_action_xlsx(ACTION_XLSX_FILE)
        if user_edits:
            for key, edits in user_edits.items():
                if key in action_feedback["items"]:
                    action_feedback["items"][key]["status"] = edits["status"]
                    action_feedback["items"][key]["owner"] = edits["owner"]
                    action_feedback["items"][key]["notes"] = edits["notes"]
                    if edits["status"] in ("resolved", "skip") and not action_feedback["items"][key].get("resolved_date"):
                        action_feedback["items"][key]["resolved_date"] = datetime.now().strftime("%Y-%m-%d")
            log.info("Merged %d user edits from action_items.xlsx", len(user_edits))

    if use_memory and event_memory.get("last_run"):
        log.info("Loaded event memory from %s.", event_memory["last_run"])
    if use_memory and legacy_memory.get("last_run"):
        log.info("Loaded legacy memory from %s.", legacy_memory["last_run"])

    # -----------------------------------------------------------------------
    # Phase 3: Create run directory (or reuse for resume)
    # -----------------------------------------------------------------------
    if args.resume:
        run_dir = args.resume
        if not os.path.isdir(run_dir):
            log.error("Resume directory does not exist: %s", run_dir)
            sys.exit(1)
    else:
        run_dir = args.run_dir or create_run_dir(RUNS_DIR)
    os.makedirs(run_dir, exist_ok=True)
    log.info("Run artifacts: %s", run_dir)

    # Load or create the per-run manifest. On resume, if no manifest exists
    # (legacy runs), reconstruct from on-disk artifacts.
    if args.resume and not os.path.exists(os.path.join(run_dir, rm.MANIFEST_FILENAME)):
        log.info("Resume dir lacks run_manifest.json; reconstructing from artifacts.")
        manifest = rm.reconstruct_from_artifacts(run_dir)
    else:
        manifest = rm.load_or_create(run_dir)
    manifest.ensure_pending([c.holding_id for c in configs])

    completed_holdings: set[str] = manifest.terminal_success_ids()
    if args.resume:
        log.info(
            "Resuming run in %s — %d holdings already completed (per manifest).",
            run_dir, len(completed_holdings),
        )

    thresholds = SelectionThresholds()
    save_run_config(run_dir, args, total_holdings, thresholds)

    try:
        # -----------------------------------------------------------------------
        # Phase 4: Process each holding
        # -----------------------------------------------------------------------
        client = anthropic.Anthropic(api_key=api_key)
        results: dict[str, list[HoldingResult]] = {}
        holding_logs: list[HoldingRunLog] = []
        all_selected_events: list[dict] = []
        failed_holdings: list[tuple[int, HoldingConfig]] = []  # (original_index, config)
        run_start = time.time()

        # Frozen snapshot of prior-run event memory. Taken at RunMemory construction
        # time, before any triage writes. Used by the agent pass so it does not
        # classify against events the triage step just added to memory this run.
        prior_event_memory = run_memory.prior_event_memory

        credit_exhausted = False

        # -----------------------------------------------------------------------
        # Phase 4a: Haiku screening (skip holdings with no material developments)
        # -----------------------------------------------------------------------
        screening_summaries: dict[str, str] = {}  # holding_id -> screening summary
        screening_logs: list[HoldingRunLog] = []

        if not args.no_screening and not args.resume:
            log.info("SCREENING PHASE: Running Haiku fast-pass on %d holdings...", len(configs))
            screened_configs = []
            skipped_count = 0

            today_str_screen = datetime.now().strftime("%Y-%m-%d")
            for i, config in enumerate(configs, 1):
                if config.holding_id in completed_holdings:
                    screened_configs.append(config)
                    continue

                # Holdings with due watch triggers bypass screening — the research
                # pass must address them even when there is no broad new news.
                active_trigs_for_screen = (
                    get_active_triggers(watch_triggers, config.holding_id, today_str_screen)
                    if use_memory else []
                )
                if active_trigs_for_screen:
                    log.info(
                        "  [%d/%d] %s — BYPASS (%d due watch trigger(s))",
                        i, len(configs), config.holding_name, len(active_trigs_for_screen),
                    )
                    screened_configs.append(config)
                    manifest.set_status(config.holding_id, rm.HoldingStatus.SCREENED_MATERIAL)
                    continue

                try:
                    screening_prompt = build_screening_prompt(config)
                    result = screen_holding(client, screening_prompt, config.holding_name)

                    # Record screening stats on a per-holding log
                    screen_log = HoldingRunLog(
                        holding_id=config.holding_id,
                        holding_name=config.holding_name,
                        search_strategy=config.search_strategy,
                    )
                    screen_log.screening_input_tokens = result.input_tokens
                    screen_log.screening_output_tokens = result.output_tokens
                    screen_log.screening_searches = result.search_count
                    screen_log.screened_material = result.has_material
                    screening_logs.append(screen_log)

                    if result.has_material:
                        log.info(
                            "  [%d/%d] %s — YES (material found)",
                            i, len(configs), config.holding_name,
                        )
                        screened_configs.append(config)
                        screening_summaries[config.holding_id] = result.summary
                        manifest.set_status(config.holding_id, rm.HoldingStatus.SCREENED_MATERIAL)
                    else:
                        log.info(
                            "  [%d/%d] %s — NO (%s)",
                            i, len(configs), config.holding_name,
                            result.summary.replace("\n", " ")[:80] if result.summary else "no developments",
                        )
                        skipped_count += 1
                        manifest.set_status(config.holding_id, rm.HoldingStatus.SCREENED_SKIP)

                except CreditExhaustedError:
                    log.error("Credits exhausted during screening. Proceeding with remaining holdings unscreened.")
                    credit_exhausted = True
                    # Add all remaining unscreened holdings
                    screened_configs.extend(configs[i:])
                    break

                except Exception as e:
                    log.warning(
                        "  [%d/%d] %s — screening failed (%s), including for safety",
                        i, len(configs), config.holding_name, e,
                    )
                    screened_configs.append(config)

                if i < len(configs):
                    time.sleep(INTER_CALL_DELAY)

            log.info(
                "Screening complete: %d material, %d skipped, %d total",
                len(screened_configs), skipped_count, len(configs),
            )
            configs = screened_configs
        elif args.no_screening:
            log.info("Screening disabled (--no-screening). Processing all %d holdings.", len(configs))

        if args.batch and not args.resume:
            # ===================================================================
            # Phase 4 (BATCH MODE): Submit all holdings as one batch, then
            # process results. 50% cheaper, avoids 529 overload errors.
            # ===================================================================
            log.info("BATCH MODE: Building prompts for %d holdings...", len(configs))

            # Build prompts for all holdings
            batch_requests = []
            config_map: dict[str, HoldingConfig] = {}  # holding_id -> config
            prompt_map: dict[str, dict] = {}  # holding_id -> {prior_items, active_trigs}

            for config in configs:
                if config.holding_id in completed_holdings:
                    continue
                prior_items = (
                    get_prior_items(legacy_memory, config.holding_name)
                    if use_memory else []
                )
                today_str = datetime.now().strftime("%Y-%m-%d")
                active_trigs = (
                    get_active_triggers(watch_triggers, config.holding_id, today_str)
                    if use_memory else []
                )
                holding_notes = get_notes_by_holding(action_feedback).get(config.holding_id, [])
                user_prompt = build_prompt(
                    config, prior_items=prior_items, active_triggers=active_trigs,
                    analyst_notes=holding_notes,
                    screening_context=screening_summaries.get(config.holding_id),
                )
                batch_requests.append({
                    "custom_id": config.holding_id,
                    "user_prompt": user_prompt,
                })
                config_map[config.holding_id] = config
                prompt_map[config.holding_id] = {
                    "prior_items": prior_items,
                    "active_trigs": active_trigs,
                    "user_prompt": user_prompt,
                }

            if batch_requests:
                log.info("Submitting batch of %d holdings...", len(batch_requests))
                try:
                    batch_results = run_research_batch(
                        client, SYSTEM_PROMPT, batch_requests
                    )
                except Exception as e:
                    log.error("Batch submission/polling failed: %s", e)
                    log.error("Falling back to sequential processing.")
                    batch_results = {}
                    # Mark all as failed so retry queue or sequential fallback can handle them
                    for req in batch_requests:
                        batch_results[req["custom_id"]] = f"BatchSubmitError: {e}"

                # Process batch results
                for holding_id, raw in batch_results.items():
                    config = config_map[holding_id]
                    run_log = HoldingRunLog(
                        holding_id=config.holding_id,
                        holding_name=config.holding_name,
                        search_strategy=config.search_strategy,
                    )
                    run_log.start_time = datetime.now().isoformat()

                    if isinstance(raw, str):
                        # Error result
                        run_log.error = raw
                        log.error("[BATCH] FAILED: %s — %s", config.holding_name, raw)
                        failed_holdings.append((0, config))
                        manifest.set_status(
                            config.holding_id, rm.HoldingStatus.FAILED, error=raw,
                        )
                        run_log.end_time = datetime.now().isoformat()
                        holding_logs.append(run_log)
                        continue

                    run_log.raw_response_success = True
                    run_log.input_tokens = raw.input_tokens
                    run_log.output_tokens = raw.output_tokens
                    run_log.cache_creation_input_tokens = raw.cache_creation_input_tokens
                    run_log.cache_read_input_tokens = raw.cache_read_input_tokens
                    run_log.search_count = raw.search_count

                    # Save raw response
                    raw_path = os.path.join(
                        run_dir, "raw_responses", f"{config.holding_id}.txt"
                    )
                    with open(raw_path, "w", encoding="utf-8") as f:
                        f.write(raw.text)

                    if raw.no_material:
                        run_log.no_material = True
                        log.info("[BATCH] %s — No material developments.", config.holding_name)
                        manifest.set_status(config.holding_id, rm.HoldingStatus.TRIAGE_DONE)
                        run_log.end_time = datetime.now().isoformat()
                        holding_logs.append(run_log)
                        continue

                    # Parse structured events + markdown (retry once on format failure)
                    parsed, retry_raw = parse_with_format_retry(
                        client, SYSTEM_PROMPT,
                        prompt_map[holding_id]["user_prompt"],
                        config.holding_name, config.holding_id, raw.text,
                    )
                    current_raw_text = raw.text
                    if retry_raw is not None:
                        run_log.input_tokens += retry_raw.input_tokens
                        run_log.output_tokens += retry_raw.output_tokens
                        run_log.cache_creation_input_tokens += retry_raw.cache_creation_input_tokens
                        run_log.cache_read_input_tokens += retry_raw.cache_read_input_tokens
                        run_log.search_count += retry_raw.search_count
                        current_raw_text = retry_raw.text
                        with open(raw_path, "w", encoding="utf-8") as f:
                            f.write(retry_raw.text)

                    run_log.candidate_event_count = len(parsed.events)

                    events_path = os.path.join(
                        run_dir, "parsed_events", f"{config.holding_id}.json"
                    )
                    with open(events_path, "w", encoding="utf-8") as f:
                        json.dump(
                            [e.to_dict() for e in parsed.events],
                            f, indent=2, ensure_ascii=False,
                        )

                    if parsed.parse_errors:
                        for err in parsed.parse_errors:
                            log.warning("  Parse: %s", err)

                    # Classify events
                    classifications = {}
                    dedup_counts = {"new": 0, "duplicate": 0, "update": 0, "escalation": 0}
                    for event in parsed.events:
                        cls = classify_event(event, event_memory) if use_memory else "new"
                        classifications[_event_cls_key(event)] = cls
                        dedup_counts[cls] = dedup_counts.get(cls, 0) + 1
                    run_log.memory_dedup_decisions = dedup_counts

                    # Select events
                    selected, decisions = select_events(
                        parsed.events, config, classifications, thresholds
                    )
                    run_log.selected_event_count = len(selected)

                    markdown = parsed.markdown if parsed.markdown else current_raw_text

                    if selected:
                        log.info(
                            "[BATCH] %s: %d/%d events selected",
                            config.holding_name, len(selected), len(parsed.events),
                        )
                        label = config.asset_type_label
                        if label not in results:
                            results[label] = []
                        results[label].append(HoldingResult(config, selected, markdown))

                        # Save selected events for resume
                        sel_path = os.path.join(
                            run_dir, "selected_events", f"{config.holding_id}.json"
                        )
                        os.makedirs(os.path.dirname(sel_path), exist_ok=True)
                        with open(sel_path, "w", encoding="utf-8") as f:
                            json.dump(
                                [e.to_dict() for e in selected],
                                f, indent=2, ensure_ascii=False,
                            )

                        for ev in selected:
                            all_selected_events.append(ev.to_dict())

                        if write_memory and parsed.events:
                            _incl = {_event_cls_key(ev) for ev in selected}
                            update_event_memory(
                                event_memory, config.holding_id, parsed.events, classifications,
                                included_keys=_incl,
                            )
                        if write_memory:
                            new_wt = []
                            for ev in selected:
                                new_wt.extend(ev.watch_triggers)
                            if new_wt:
                                add_watch_triggers(
                                    watch_triggers, config.holding_id,
                                    config.holding_name, new_wt
                                )
                            active_trigs = prompt_map[holding_id]["active_trigs"]
                            if active_trigs and selected:
                                addressed = match_triggers_to_events(active_trigs, selected)
                                if addressed:
                                    resolve_triggers(
                                        watch_triggers, config.holding_id, addressed
                                    )

                        # Memory summarization (synchronous — depends on result)
                        if write_memory:
                            new_items = summarize_for_memory(
                                client, config.holding_name, markdown
                            )
                            update_legacy_memory(
                                legacy_memory, config.holding_name, new_items
                            )
                            time.sleep(INTER_CALL_DELAY)
                    else:
                        run_log.no_material = True
                        log.info("[BATCH] %s — No material events after selection.", config.holding_name)

                    manifest.set_status(config.holding_id, rm.HoldingStatus.TRIAGE_DONE)
                    run_log.end_time = datetime.now().isoformat()
                    holding_logs.append(run_log)

                log.info(
                    "Batch processing complete: %d succeeded, %d failed.",
                    len(batch_results) - len(failed_holdings), len(failed_holdings),
                )

        else:
            # ===================================================================
            # Phase 4 (SEQUENTIAL MODE): Process holdings one at a time
            # ===================================================================

            for i, config in enumerate(configs, 1):
                # Resume: skip holdings already completed in a previous run
                status = manifest.get_status(config.holding_id)
                if status in rm.TERMINAL_SUCCESS_STATUSES:
                    log.info(
                        "[%d/%d] SKIP (resumed): %s — status=%s",
                        i, len(configs), config.holding_name, status.value,
                    )
                    continue

                # Early exit if credits were exhausted on a prior holding
                if credit_exhausted:
                    run_log = HoldingRunLog(
                        holding_id=config.holding_id,
                        holding_name=config.holding_name,
                        search_strategy=config.search_strategy,
                        error="Skipped — API credits exhausted",
                    )
                    run_log.start_time = run_log.end_time = datetime.now().isoformat()
                    holding_logs.append(run_log)
                    continue

                run_log = HoldingRunLog(
                    holding_id=config.holding_id,
                    holding_name=config.holding_name,
                    search_strategy=config.search_strategy,
                )
                run_log.start_time = datetime.now().isoformat()
                hold_start = time.time()

                log.info(
                    "[%d/%d] Processing: %s (%s) [strategy=%s]",
                    i, len(configs), config.holding_name, config.ticker_display,
                    config.search_strategy,
                )

                try:
                    # Step A: Get legacy prior items for prompt injection
                    prior_items = (
                        get_prior_items(legacy_memory, config.holding_name)
                        if use_memory
                        else []
                    )
                    if prior_items:
                        log.info("  %d prior items in legacy memory", len(prior_items))

                    # Step A2: Get active watch triggers for this holding
                    today_str = datetime.now().strftime("%Y-%m-%d")
                    active_trigs = (
                        get_active_triggers(watch_triggers, config.holding_id, today_str)
                        if use_memory
                        else []
                    )
                    if active_trigs:
                        log.info("  %d active watch triggers due", len(active_trigs))

                    # Step B: Build prompt from config
                    holding_notes = get_notes_by_holding(action_feedback).get(config.holding_id, [])
                    user_prompt = build_prompt(
                        config, prior_items=prior_items, active_triggers=active_trigs,
                        analyst_notes=holding_notes,
                        screening_context=screening_summaries.get(config.holding_id),
                    )

                    # Step C: Call Claude
                    raw_response = query_holding(
                        client, SYSTEM_PROMPT, user_prompt, config.holding_name
                    )
                    run_log.raw_response_success = True
                    run_log.input_tokens = raw_response.input_tokens
                    run_log.output_tokens = raw_response.output_tokens
                    run_log.cache_creation_input_tokens = raw_response.cache_creation_input_tokens
                    run_log.cache_read_input_tokens = raw_response.cache_read_input_tokens
                    run_log.search_count = raw_response.search_count

                    # Save raw response
                    raw_path = os.path.join(
                        run_dir, "raw_responses", f"{config.holding_id}.txt"
                    )
                    with open(raw_path, "w", encoding="utf-8") as f:
                        f.write(raw_response.text)

                    if raw_response.no_material:
                        run_log.no_material = True
                        log.info("  No material developments.")
                        manifest.set_status(config.holding_id, rm.HoldingStatus.TRIAGE_DONE)
                        run_log.end_time = datetime.now().isoformat()
                        run_log.duration_seconds = round(time.time() - hold_start, 2)
                        holding_logs.append(run_log)
                        if i < len(configs):
                            time.sleep(INTER_CALL_DELAY)
                        continue

                    # Step D: Parse structured events + markdown (retry once on format failure)
                    parsed, retry_raw = parse_with_format_retry(
                        client, SYSTEM_PROMPT, user_prompt,
                        config.holding_name, config.holding_id, raw_response.text,
                    )
                    if retry_raw is not None:
                        run_log.input_tokens += retry_raw.input_tokens
                        run_log.output_tokens += retry_raw.output_tokens
                        run_log.cache_creation_input_tokens += retry_raw.cache_creation_input_tokens
                        run_log.cache_read_input_tokens += retry_raw.cache_read_input_tokens
                        run_log.search_count += retry_raw.search_count
                        with open(raw_path, "w", encoding="utf-8") as f:
                            f.write(retry_raw.text)
                    run_log.candidate_event_count = len(parsed.events)

                    # Save parsed events
                    events_path = os.path.join(
                        run_dir, "parsed_events", f"{config.holding_id}.json"
                    )
                    with open(events_path, "w", encoding="utf-8") as f:
                        json.dump(
                            [e.to_dict() for e in parsed.events],
                            f,
                            indent=2,
                            ensure_ascii=False,
                        )

                    if parsed.parse_errors:
                        for err in parsed.parse_errors:
                            log.warning("  Parse: %s", err)

                    # Step E: Classify events against memory
                    classifications = {}
                    dedup_counts = {"new": 0, "duplicate": 0, "update": 0, "escalation": 0}
                    for event in parsed.events:
                        cls = classify_event(event, event_memory) if use_memory else "new"
                        classifications[_event_cls_key(event)] = cls
                        dedup_counts[cls] = dedup_counts.get(cls, 0) + 1
                    run_log.memory_dedup_decisions = dedup_counts

                    # Step F: Select events via inclusion rules
                    selected, decisions = select_events(
                        parsed.events, config, classifications, thresholds
                    )
                    run_log.selected_event_count = len(selected)

                    # Use markdown from parsed response (or fallback to raw text)
                    markdown = parsed.markdown if parsed.markdown else raw_response.text

                    if selected:
                        log.info(
                            "  %d/%d events selected, dedup: %s",
                            len(selected), len(parsed.events), dedup_counts,
                        )

                        label = config.asset_type_label
                        if label not in results:
                            results[label] = []
                        results[label].append(
                            HoldingResult(config, selected, markdown)
                        )

                        # Save selected events for resume
                        sel_path = os.path.join(
                            run_dir, "selected_events", f"{config.holding_id}.json"
                        )
                        os.makedirs(os.path.dirname(sel_path), exist_ok=True)
                        with open(sel_path, "w", encoding="utf-8") as f:
                            json.dump(
                                [e.to_dict() for e in selected],
                                f, indent=2, ensure_ascii=False,
                            )

                        # Collect for run artifact
                        for ev in selected:
                            all_selected_events.append(ev.to_dict())

                        # Step G: Update event memory (all parsed events to refresh
                        # last_seen_at; included_keys tracks which were rendered)
                        if write_memory and parsed.events:
                            _incl = {_event_cls_key(ev) for ev in selected}
                            update_event_memory(
                                event_memory, config.holding_id, parsed.events, classifications,
                                included_keys=_incl,
                            )

                        # Step G2: Collect watch triggers from events
                        if write_memory:
                            new_wt = []
                            for ev in selected:
                                new_wt.extend(ev.watch_triggers)
                            if new_wt:
                                add_watch_triggers(
                                    watch_triggers, config.holding_id,
                                    config.holding_name, new_wt
                                )
                                log.info("  %d new watch triggers stored", len(new_wt))

                            # Only resolve triggers that a selected event actually addresses
                            if active_trigs and selected:
                                addressed = match_triggers_to_events(active_trigs, selected)
                                if addressed:
                                    resolve_triggers(
                                        watch_triggers, config.holding_id, addressed
                                    )
                                    log.info("  %d/%d triggers resolved by selected events", len(addressed), len(active_trigs))

                        # Step G3: Update legacy memory
                        if write_memory:
                            new_items = summarize_for_memory(
                                client, config.holding_name, markdown
                            )
                            update_legacy_memory(
                                legacy_memory, config.holding_name, new_items
                            )
                            time.sleep(INTER_CALL_DELAY)
                    else:
                        run_log.no_material = True
                        if markdown and not selected:
                            log.info("  Markdown present but no structured events passed selection — excluded.")
                        else:
                            log.info("  No material events after selection.")

                    manifest.set_status(config.holding_id, rm.HoldingStatus.TRIAGE_DONE)

                except CreditExhaustedError as e:
                    run_log.error = f"CreditExhaustedError: {e}"
                    log.error(
                        "[%d/%d] FAILED: %s — %s",
                        i, len(configs), config.holding_name, e,
                    )
                    credit_exhausted = True
                    manifest.set_status(
                        config.holding_id, rm.HoldingStatus.FAILED,
                        error=f"CreditExhaustedError: {e}",
                    )
                    log.error(
                        "Stopping research — %d/%d holdings remaining. "
                        "Use --resume %s to continue after adding credits.",
                        len(configs) - i, len(configs), run_dir,
                    )

                except Exception as e:
                    run_log.error = f"{type(e).__name__}: {e}"
                    log.error(
                        "[%d/%d] FAILED: %s — %s",
                        i, len(configs), config.holding_name, e,
                    )
                    log.debug(traceback.format_exc())
                    failed_holdings.append((i, config))
                    manifest.set_status(
                        config.holding_id, rm.HoldingStatus.FAILED,
                        error=f"{type(e).__name__}: {e}",
                    )

                run_log.end_time = datetime.now().isoformat()
                run_log.duration_seconds = round(time.time() - hold_start, 2)
                holding_logs.append(run_log)

                # Pace API calls
                if i < len(configs):
                    time.sleep(INTER_CALL_DELAY)

        # -----------------------------------------------------------------------
        # Phase 4b: Reload previously-completed holdings (resume mode)
        # -----------------------------------------------------------------------
        if completed_holdings:
            log.info("Reloading %d previously-completed holdings for memo compilation.", len(completed_holdings))
            raw_dir = os.path.join(run_dir, "raw_responses")
            selected_dir = os.path.join(run_dir, "selected_events")
            events_dir = os.path.join(run_dir, "parsed_events")
            for config in configs:
                if config.holding_id not in completed_holdings:
                    continue
                raw_path = os.path.join(raw_dir, f"{config.holding_id}.txt")
                if not os.path.exists(raw_path):
                    continue
                with open(raw_path, "r", encoding="utf-8") as f:
                    raw_text = f.read()
                if not raw_text.strip() or "NO MATERIAL DEVELOPMENTS" in raw_text.upper():
                    continue

                # Re-parse events and markdown
                parsed = parse_response(raw_text, config.holding_id)

                # Reload selected events (preferred), fall back to parsed with re-selection
                sel_path = os.path.join(selected_dir, f"{config.holding_id}.json")
                events_path = os.path.join(events_dir, f"{config.holding_id}.json")
                selected = None
                if os.path.exists(sel_path):
                    try:
                        with open(sel_path, "r", encoding="utf-8") as f:
                            saved = json.load(f)
                        selected = [StructuredEvent.from_dict(e) for e in saved]
                    except Exception:
                        pass
                if selected is None and os.path.exists(events_path):
                    # Legacy: only parsed events available — re-run selection
                    log.warning("  %s: no selected_events artifact, re-selecting from parsed", config.holding_name)
                    try:
                        with open(events_path, "r", encoding="utf-8") as f:
                            saved = json.load(f)
                        candidates = [StructuredEvent.from_dict(e) for e in saved]
                        classifications = {}
                        for event in candidates:
                            cls = classify_event(event, event_memory) if use_memory else "new"
                            classifications[_event_cls_key(event)] = cls
                        selected, _ = select_events(candidates, config, classifications, thresholds)
                    except Exception:
                        selected = parsed.events
                if selected is None:
                    selected = parsed.events

                markdown = parsed.markdown if parsed.markdown else raw_text
                if selected:
                    label = config.asset_type_label
                    if label not in results:
                        results[label] = []
                    results[label].append(HoldingResult(config, selected, markdown))
                    log.info("  Reloaded: %s (%d events)", config.holding_name, len(selected))

        # -----------------------------------------------------------------------
        # Phase 4c: Retry queue — re-attempt failed holdings after cooldown
        # -----------------------------------------------------------------------
        if failed_holdings and not credit_exhausted:
            RETRY_COOLDOWN = 120  # seconds — let API pressure subside
            log.info(
                "Retry queue: %d failed holdings. Cooling down %ds before retrying...",
                len(failed_holdings), RETRY_COOLDOWN,
            )
            time.sleep(RETRY_COOLDOWN)

            recovered = 0
            for orig_idx, config in failed_holdings:
                if credit_exhausted:
                    break

                run_log = HoldingRunLog(
                    holding_id=config.holding_id,
                    holding_name=config.holding_name,
                    search_strategy=config.search_strategy,
                )
                run_log.start_time = datetime.now().isoformat()
                hold_start = time.time()

                log.info(
                    "[RETRY %d/%d] %s (%s)",
                    failed_holdings.index((orig_idx, config)) + 1,
                    len(failed_holdings),
                    config.holding_name,
                    config.ticker_display,
                )

                try:
                    prior_items = (
                        get_prior_items(legacy_memory, config.holding_name)
                        if use_memory else []
                    )
                    today_str = datetime.now().strftime("%Y-%m-%d")
                    active_trigs = (
                        get_active_triggers(watch_triggers, config.holding_id, today_str)
                        if use_memory else []
                    )
                    holding_notes = get_notes_by_holding(action_feedback).get(config.holding_id, [])
                    user_prompt = build_prompt(
                        config, prior_items=prior_items, active_triggers=active_trigs,
                        analyst_notes=holding_notes,
                    )

                    raw_response = query_holding(
                        client, SYSTEM_PROMPT, user_prompt, config.holding_name
                    )
                    run_log.raw_response_success = True
                    run_log.input_tokens = raw_response.input_tokens
                    run_log.output_tokens = raw_response.output_tokens
                    run_log.cache_creation_input_tokens = raw_response.cache_creation_input_tokens
                    run_log.cache_read_input_tokens = raw_response.cache_read_input_tokens
                    run_log.search_count = raw_response.search_count

                    raw_path = os.path.join(
                        run_dir, "raw_responses", f"{config.holding_id}.txt"
                    )
                    with open(raw_path, "w", encoding="utf-8") as f:
                        f.write(raw_response.text)

                    if raw_response.no_material:
                        run_log.no_material = True
                        log.info("  [RETRY] No material developments.")
                    else:
                        parsed, retry_raw = parse_with_format_retry(
                            client, SYSTEM_PROMPT, user_prompt,
                            config.holding_name, config.holding_id, raw_response.text,
                        )
                        current_raw_text = raw_response.text
                        if retry_raw is not None:
                            run_log.input_tokens += retry_raw.input_tokens
                            run_log.output_tokens += retry_raw.output_tokens
                            run_log.cache_creation_input_tokens += retry_raw.cache_creation_input_tokens
                            run_log.cache_read_input_tokens += retry_raw.cache_read_input_tokens
                            run_log.search_count += retry_raw.search_count
                            current_raw_text = retry_raw.text
                            with open(raw_path, "w", encoding="utf-8") as f:
                                f.write(retry_raw.text)
                        run_log.candidate_event_count = len(parsed.events)

                        events_path = os.path.join(
                            run_dir, "parsed_events", f"{config.holding_id}.json"
                        )
                        with open(events_path, "w", encoding="utf-8") as f:
                            json.dump(
                                [e.to_dict() for e in parsed.events],
                                f, indent=2, ensure_ascii=False,
                            )

                        classifications = {}
                        dedup_counts = {"new": 0, "duplicate": 0, "update": 0, "escalation": 0}
                        for event in parsed.events:
                            cls = classify_event(event, event_memory) if use_memory else "new"
                            classifications[_event_cls_key(event)] = cls
                            dedup_counts[cls] = dedup_counts.get(cls, 0) + 1
                        run_log.memory_dedup_decisions = dedup_counts

                        selected, decisions = select_events(
                            parsed.events, config, classifications, thresholds
                        )
                        run_log.selected_event_count = len(selected)

                        markdown = parsed.markdown if parsed.markdown else current_raw_text

                        if selected:
                            log.info(
                                "  [RETRY] %d/%d events selected, dedup: %s",
                                len(selected), len(parsed.events), dedup_counts,
                            )
                            label = config.asset_type_label
                            if label not in results:
                                results[label] = []
                            results[label].append(HoldingResult(config, selected, markdown))
                            for ev in selected:
                                all_selected_events.append(ev.to_dict())

                            if write_memory and parsed.events:
                                _incl = {_event_cls_key(ev) for ev in selected}
                                update_event_memory(
                                    event_memory, config.holding_id, parsed.events, classifications,
                                    included_keys=_incl,
                                )
                            if write_memory:
                                new_wt = []
                                for ev in selected:
                                    new_wt.extend(ev.watch_triggers)
                                if new_wt:
                                    add_watch_triggers(
                                        watch_triggers, config.holding_id,
                                        config.holding_name, new_wt
                                    )
                                if active_trigs and selected:
                                    addressed = match_triggers_to_events(active_trigs, selected)
                                    if addressed:
                                        resolve_triggers(
                                            watch_triggers, config.holding_id, addressed
                                        )
                            if write_memory:
                                new_items = summarize_for_memory(
                                    client, config.holding_name, markdown
                                )
                                update_legacy_memory(
                                    legacy_memory, config.holding_name, new_items
                                )

                    recovered += 1
                    log.info("  [RETRY] Recovered: %s", config.holding_name)
                    manifest.set_status(config.holding_id, rm.HoldingStatus.TRIAGE_DONE)

                except CreditExhaustedError as e:
                    run_log.error = f"CreditExhaustedError: {e}"
                    log.error("[RETRY] Credits exhausted at %s", config.holding_name)
                    credit_exhausted = True
                    # status remains FAILED from the earlier attempt

                except Exception as e:
                    run_log.error = f"RETRY {type(e).__name__}: {e}"
                    log.error(
                        "[RETRY] Failed again: %s — %s", config.holding_name, e
                    )
                    # status remains FAILED; update error text
                    manifest.set_status(
                        config.holding_id, rm.HoldingStatus.FAILED,
                        error=f"RETRY {type(e).__name__}: {e}",
                    )

                run_log.end_time = datetime.now().isoformat()
                run_log.duration_seconds = round(time.time() - hold_start, 2)
                holding_logs.append(run_log)
                time.sleep(INTER_CALL_DELAY)

            log.info(
                "Retry queue complete: %d/%d recovered.",
                recovered, len(failed_holdings),
            )

        # -----------------------------------------------------------------------
        # Phase 4.5: Agent deep-dive for holdings with material findings
        # -----------------------------------------------------------------------
        use_agent = not args.no_agent and not credit_exhausted
        max_run_cost = args.max_run_cost or float(os.environ.get("MAX_RUN_COST_USD", "80"))
        agent_candidates_skipped = 0

        if use_agent:
            # Identify holdings with material findings that could benefit from deeper research
            agent_candidates = []
            for label, holding_results in results.items():
                for hr in holding_results:
                    if hr.selected_events:  # Has material findings from triage pass
                        agent_candidates.append(hr)

            if agent_candidates:
                # Sort candidates so fund-family primaries are researched before siblings.
                # This enables injecting the primary's findings into the sibling's prompt.
                agent_candidates.sort(
                    key=lambda hr: (
                        0 if hr.config.fund_family_primary else 1,
                        hr.config.fund_family or "",
                    )
                )

                log.info(
                    "Agent deep-dive: %d holdings with material findings eligible for deeper research.",
                    len(agent_candidates),
                )

                # Estimate current cost from actual token usage
                current_cost_est = sum(
                    estimate_token_cost(
                        h.input_tokens + h.agent_input_tokens,
                        h.output_tokens + h.agent_output_tokens,
                        h.cache_creation_input_tokens + h.agent_cache_creation_input_tokens,
                        h.cache_read_input_tokens + h.agent_cache_read_input_tokens,
                        h.search_count + h.agent_searches,
                    )
                    for h in holding_logs
                )
                remaining_budget = max_run_cost - current_cost_est

                # Track completed results by fund_family for sibling injection.
                # Seed with triage results so siblings get context even if primary
                # wasn't an agent candidate.
                family_results: dict[str, str] = {}  # fund_family -> markdown
                for label, holding_results in results.items():
                    for _hr in holding_results:
                        fam = _hr.config.fund_family
                        if fam and _hr.config.fund_family_primary and _hr.markdown:
                            family_results[fam] = _hr.markdown

                agent_count = 0
                agent_candidates_skipped = 0
                for hr in agent_candidates:
                    if credit_exhausted:
                        break

                    config = hr.config
                    budget = AgentBudget.from_priority(config.priority_tier)

                    # Estimate cost for this holding and check budget
                    est_cost = {
                        "high": 0.80, "medium": 0.50, "low": 0.25,
                    }.get(config.priority_tier, 0.50)

                    if remaining_budget < est_cost:
                        agent_candidates_skipped = len(agent_candidates) - agent_count
                        log.warning(
                            "Agent budget exhausted (est remaining: $%.2f). "
                            "Skipping remaining %d agent candidates.",
                            remaining_budget,
                            agent_candidates_skipped,
                        )
                        break

                    hold_start = time.time()
                    log.info(
                        "[AGENT %d/%d] Deep-diving: %s (%s) [priority=%s, max_turns=%d]",
                        agent_count + 1, len(agent_candidates),
                        config.holding_name, config.ticker_display,
                        config.priority_tier, budget.max_turns,
                    )

                    try:
                        # Build agent-specific prompt with event memory context
                        prior_items = (
                            get_prior_items(legacy_memory, config.holding_name)
                            if use_memory else []
                        )
                        today_str = datetime.now().strftime("%Y-%m-%d")
                        active_trigs = (
                            get_active_triggers(watch_triggers, config.holding_id, today_str)
                            if use_memory else []
                        )
                        holding_notes = get_notes_by_holding(action_feedback).get(config.holding_id, [])

                        # Build the user prompt (same as triage, but with event context)
                        user_prompt = build_prompt(
                            config, prior_items=prior_items, active_triggers=active_trigs,
                            analyst_notes=holding_notes,
                        )

                        # Add structured event memory context
                        event_context = get_event_context_for_agent(event_memory, config.holding_id)
                        if event_context:
                            user_prompt += "\n\n" + event_context

                        # Inject sibling fund context to avoid repeating GP-level findings
                        if config.fund_family and not config.fund_family_primary:
                            sibling_md = family_results.get(config.fund_family)
                            if sibling_md:
                                user_prompt += (
                                    "\n\nSIBLING FUND CONTEXT — The following was already "
                                    "reported for another fund in the same GP/family. "
                                    "DO NOT repeat GP-level, firm-level, or shared personnel "
                                    "developments already covered below. Focus exclusively on "
                                    "developments specific to THIS fund vehicle: deployment "
                                    "status, capital calls, distributions, DPI, NAV, "
                                    "fund-specific personnel, and any divergence from the "
                                    "sibling fund.\n\n"
                                    "--- BEGIN SIBLING FUND FINDINGS ---\n"
                                    f"{sibling_md[:6000]}\n"
                                    "--- END SIBLING FUND FINDINGS ---"
                                )

                        # Build agent system prompt (standard + agent instructions)
                        agent_sys_prompt = build_agent_system_prompt(config)

                        # Get search categories for completeness tool
                        search_cats = get_search_category_names(config)

                        # Run the agent
                        agent_result = research_holding(
                            client=client,
                            config=config,
                            system_prompt=agent_sys_prompt,
                            user_prompt=user_prompt,
                            search_categories=search_cats,
                            budget=budget,
                        )

                        if agent_result.raw_text and not agent_result.no_material:
                            # Re-parse the agent's output through the same pipeline
                            agent_parsed = parse_response(agent_result.raw_text, config.holding_id)

                            if agent_parsed.events:
                                # Classify and select agent events against the
                                # PRIOR-run event memory snapshot — not the live
                                # memory, which triage just mutated this run.
                                agent_classifications = {}
                                agent_dedup = {"new": 0, "duplicate": 0, "update": 0, "escalation": 0}
                                for event in agent_parsed.events:
                                    cls = classify_event(event, prior_event_memory) if use_memory else "new"
                                    agent_classifications[_event_cls_key(event)] = cls
                                    agent_dedup[cls] = agent_dedup.get(cls, 0) + 1

                                agent_selected, _ = select_events(
                                    agent_parsed.events, config, agent_classifications, thresholds
                                )

                                if agent_selected:
                                    agent_markdown = agent_parsed.markdown if agent_parsed.markdown else agent_result.raw_text

                                    # Merge agent results: replace existing holding result
                                    # with the deeper agent result
                                    for result_list in results.values():
                                        for idx, existing_hr in enumerate(result_list):
                                            if existing_hr.config.holding_id == config.holding_id:
                                                if args.compare_mode:
                                                    # Save both versions side-by-side
                                                    compare_dir = os.path.join(run_dir, "agent_comparison")
                                                    os.makedirs(compare_dir, exist_ok=True)
                                                    with open(os.path.join(compare_dir, f"{config.holding_id}_triage.txt"), "w", encoding="utf-8") as f:
                                                        f.write(existing_hr.markdown)
                                                    with open(os.path.join(compare_dir, f"{config.holding_id}_agent.txt"), "w", encoding="utf-8") as f:
                                                        f.write(agent_markdown)
                                                    with open(os.path.join(compare_dir, f"{config.holding_id}_agent_meta.json"), "w", encoding="utf-8") as f:
                                                        json.dump({
                                                            "turns_used": agent_result.turns_used,
                                                            "searches_used": agent_result.searches_used,
                                                            "tools_used": agent_result.tools_used,
                                                            "input_tokens": agent_result.total_input_tokens,
                                                            "output_tokens": agent_result.total_output_tokens,
                                                            "duration_seconds": agent_result.duration_seconds,
                                                            "terminated_by": agent_result.terminated_by,
                                                            "triage_events": len(existing_hr.selected_events),
                                                            "agent_events": len(agent_selected),
                                                        }, f, indent=2)

                                                # Replace with agent result (deeper research takes precedence)
                                                result_list[idx] = HoldingResult(config, agent_selected, agent_markdown)

                                                # Update tracking — drop this holding's triage
                                                # entries so synthesis doesn't see both versions.
                                                all_selected_events[:] = [
                                                    e for e in all_selected_events
                                                    if e.get("holding_id") != config.holding_id
                                                ]
                                                for ev in agent_selected:
                                                    all_selected_events.append(ev.to_dict())

                                                log.info(
                                                    "  [AGENT] %s: %d events (was %d from triage), "
                                                    "%d turns, %d searches, %.1fs",
                                                    config.holding_name,
                                                    len(agent_selected),
                                                    len(existing_hr.selected_events),
                                                    agent_result.turns_used,
                                                    agent_result.searches_used,
                                                    agent_result.duration_seconds,
                                                )
                                                break

                                    # Store results for sibling fund dedup
                                    if config.fund_family:
                                        family_results[config.fund_family] = agent_markdown

                                    # Update memory with agent findings
                                    if write_memory:
                                        _incl = {_event_cls_key(ev) for ev in agent_selected}
                                        update_event_memory(
                                            event_memory, config.holding_id,
                                            agent_parsed.events, agent_classifications,
                                            included_keys=_incl,
                                        )
                                        new_wt = []
                                        for ev in agent_selected:
                                            new_wt.extend(ev.watch_triggers)
                                        if new_wt:
                                            add_watch_triggers(
                                                watch_triggers, config.holding_id,
                                                config.holding_name, new_wt,
                                            )
                            else:
                                log.info("  [AGENT] %s: no structured events in agent output", config.holding_name)
                        else:
                            log.info("  [AGENT] %s: agent returned no material", config.holding_name)

                        # Save agent raw response
                        agent_raw_path = os.path.join(
                            run_dir, "raw_responses", f"{config.holding_id}_agent.txt"
                        )
                        with open(agent_raw_path, "w", encoding="utf-8") as f:
                            f.write(agent_result.raw_text)

                        # Record agent token usage on the holding's run log
                        for hl in holding_logs:
                            if hl.holding_id == config.holding_id:
                                hl.agent_input_tokens = agent_result.total_input_tokens
                                hl.agent_output_tokens = agent_result.total_output_tokens
                                hl.agent_cache_creation_input_tokens = agent_result.cache_creation_input_tokens
                                hl.agent_cache_read_input_tokens = agent_result.cache_read_input_tokens
                                hl.agent_turns = agent_result.turns_used
                                hl.agent_searches = agent_result.searches_used
                                hl.agent_terminated_by = agent_result.terminated_by
                                break

                        # Deduct actual agent cost from budget
                        actual_agent_cost = estimate_token_cost(
                            agent_result.total_input_tokens,
                            agent_result.total_output_tokens,
                            agent_result.cache_creation_input_tokens,
                            agent_result.cache_read_input_tokens,
                            agent_result.searches_used,
                        )
                        remaining_budget -= actual_agent_cost
                        agent_count += 1
                        manifest.set_status(config.holding_id, rm.HoldingStatus.AGENT_DONE)

                    except CreditExhaustedError as e:
                        log.error("[AGENT] Credits exhausted at %s", config.holding_name)
                        credit_exhausted = True

                    except Exception as e:
                        log.error(
                            "[AGENT] Failed for %s: %s", config.holding_name, e,
                        )
                        log.debug(traceback.format_exc())
                        # Leave status at TRIAGE_DONE — triage output is still
                        # usable. Agent failure does not revert the state to FAILED.

                    # Pace between agent runs
                    time.sleep(INTER_CALL_DELAY)

                log.info("Agent deep-dive complete: %d/%d holdings processed.", agent_count, len(agent_candidates))
            else:
                log.info("Agent deep-dive: no holdings with material findings — skipping.")
        elif args.no_agent:
            log.info("Agent deep-dive: skipped (--no-agent flag).")

        # -----------------------------------------------------------------------
        # Phase 5: Compile memos
        # -----------------------------------------------------------------------
        update_count = sum(len(v) for v in results.values())
        log.info("Compiling memos: %d holdings with updates.", update_count)

        # Collect action items and merge into feedback before rendering
        if write_memory:
            collected = collect_action_items(results)
            action_feedback = merge_feedback(action_feedback, collected)
            log.info("Action feedback: %d total items tracked.", len(action_feedback.get("items", {})))

        suppressed_actions = get_suppressed_keys(action_feedback) if use_memory else set()
        all_pending = get_all_pending_triggers(watch_triggers) if use_memory else []
        pending_for_memo = filter_triggers_for_memo(all_pending) if all_pending else []
        if all_pending and len(pending_for_memo) < len(all_pending):
            log.info(
                "Watch trigger memo filter: showing %d of %d pending triggers (%d hidden as out-of-window).",
                len(pending_for_memo), len(all_pending),
                len(all_pending) - len(pending_for_memo),
            )
        team_memo = compile_team_memo(
            results, total_holdings, pending_for_memo,
            suppressed_actions=suppressed_actions,
        )
        # Cross-portfolio synthesis
        synthesis_text = None
        if not args.no_synthesis and all_selected_events and len(results) > 1:
            log.info("Generating cross-portfolio synthesis...")
            holding_names = {c.holding_id: c.holding_name for c in configs}
            synth_prompt = build_synthesis_prompt(all_selected_events, holding_names)
            synth_result = generate_synthesis(client, synth_prompt)
            if synth_result.text:
                synthesis_text = synth_result.text
                log.info(
                    "Synthesis complete (%d tokens in, %d out)",
                    synth_result.input_tokens, synth_result.output_tokens,
                )
            else:
                log.info("Synthesis returned empty — skipping Portfolio Connections section.")
        elif args.no_synthesis:
            log.info("Synthesis disabled (--no-synthesis).")

        exec_summary = compile_executive_summary(results, total_holdings, synthesis=synthesis_text)

        # -----------------------------------------------------------------------
        # Phase 6: Save run artifacts
        # -----------------------------------------------------------------------
        # Selected events
        with open(os.path.join(run_dir, "selected_events.json"), "w", encoding="utf-8") as f:
            json.dump(all_selected_events, f, indent=2, ensure_ascii=False)

        # Memos
        with open(os.path.join(run_dir, "team_memo.md"), "w", encoding="utf-8") as f:
            f.write(team_memo)
        with open(os.path.join(run_dir, "executive_summary.md"), "w", encoding="utf-8") as f:
            f.write(exec_summary)

        # Merge screening stats into holding logs
        if screening_logs:
            screening_by_id = {sl.holding_id: sl for sl in screening_logs}
            processed_ids = {hl.holding_id for hl in holding_logs}
            # Merge screening fields into existing holding logs
            for hl in holding_logs:
                sl = screening_by_id.get(hl.holding_id)
                if sl:
                    hl.screening_input_tokens = sl.screening_input_tokens
                    hl.screening_output_tokens = sl.screening_output_tokens
                    hl.screening_searches = sl.screening_searches
                    hl.screened_material = sl.screened_material
            # Add screening-only logs for holdings that were screened out (no main processing)
            for sl in screening_logs:
                if sl.holding_id not in processed_ids:
                    sl.no_material = True
                    sl.start_time = sl.end_time = datetime.now().isoformat()
                    holding_logs.append(sl)

        # Run summary (must happen before PDF generation so report data is available)
        run_duration = time.time() - run_start
        run_summary = save_run_summary(
            run_dir, holding_logs, run_duration,
            max_run_cost=max_run_cost,
            credit_exhausted=credit_exhausted,
            agent_candidates_skipped=agent_candidates_skipped,
        )

        # Pipeline performance report
        report_html, report_pdf = generate_run_report(run_summary)
        with open(os.path.join(run_dir, "pipeline_report.html"), "w", encoding="utf-8") as f:
            f.write(report_html)
        log.info("Pipeline report generated (%d KB)", len(report_pdf) // 1024)

        # PDFs in run directory
        save_pdfs(exec_summary, team_memo, run_dir, run_report_pdf=report_pdf)

        # Action items checklist
        if write_memory:
            generate_action_xlsx(action_feedback, os.path.join(run_dir, "action_items.xlsx"))
            generate_action_xlsx(action_feedback, ACTION_XLSX_FILE)

        # -----------------------------------------------------------------------
        # Phase 7: Commit memory atomically (one commit call writes all four files)
        # -----------------------------------------------------------------------
        if write_memory:
            run_memory.commit()
    except BaseException:
        if write_memory:
            try:
                staged_path = run_memory.dump_crash_recovery(run_dir)
                log.error(
                    "Pipeline failed; staged memory dumped to %s. "
                    "Next run will auto-recover these updates.",
                    staged_path,
                )
            except Exception as _dump_exc:
                log.error("Failed to dump crash-recovery memory: %s", _dump_exc)
        raise

    # -----------------------------------------------------------------------
    # Phase 8: Output + delivery
    # -----------------------------------------------------------------------
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(team_memo)
        log.info("Team memo saved to %s", args.output)
        exec_output = args.output.replace(".md", "_executive.md").replace(
            ".html", "_executive.html"
        )
        if exec_output == args.output:
            exec_output = args.output + "_executive"
        with open(exec_output, "w", encoding="utf-8") as f:
            f.write(exec_summary)
        log.info("Executive summary saved to %s", exec_output)

    if args.no_email or args.dry_run:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print("\n=== EXECUTIVE SUMMARY ===\n")
        print(exec_summary)
        print("\n=== INVESTMENT TEAM MEMO ===\n")
        print(team_memo)
    else:
        log.info("Sending memos to: %s", ", ".join(recipients))
        try:
            send_memos(
                exec_summary, team_memo, smtp_password, from_email, recipients,
                run_report_pdf=report_pdf,
            )
        except Exception as e:
            log.error("Email delivery failed (non-fatal): %s", e)
            log.error("Memos were generated successfully — fix email config and resend manually.")

    # Archive
    archive_memos(exec_summary, team_memo, ARCHIVE_DIR, run_report_pdf=report_pdf)

    log.info("Pipeline complete. Run artifacts: %s", run_dir)


if __name__ == "__main__":
    main()
