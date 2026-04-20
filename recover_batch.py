"""
Recover a weekly memo from a completed but not-post-processed batch.

Motivation: on 2026-04-17 the scheduled run hit the 4-hour GitHub Actions
ceiling after Anthropic's Batch API took 3h51m to return. The batch itself
succeeded (25/25), but the runner was cancelled before memo assembly. Anthropic
retains batch results for 29 days, so we can recover without re-running
anything that hits the paid web_search API.

Usage:
    python recover_batch.py \\
        --batch-id msgbatch_018rQEMyg4JqS6MupqeCuACa \\
        --run-dir runs/2026-04-17_1049 \\
        [--send]

Behaviour:
    - Fetches batch results via the existing Anthropic client.
    - Writes raw responses into <run-dir>/raw_responses/.
    - Re-parses, classifies (read-only lookup against event_memory.json),
      and re-selects events using the thresholds saved in run_config.json.
    - Renders team + executive memos, saves markdown + PDFs under <run-dir>.
    - Optionally sends both memos via SMTP (same env vars as main.py).

Does NOT modify memo_memory.json, event_memory.json, or watch_triggers.json.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime

import anthropic

try:
    from dotenv import load_dotenv
    load_dotenv(override=True)
except ImportError:
    pass

from batch_client import collect_batch_results
from config_loader import load_portfolio
from delivery import save_pdfs, send_memos
from event_parser import parse_response, StructuredEvent
from event_selector import SelectionThresholds, select_events
from memo_renderer import (
    HoldingResult,
    compile_team_memo,
    compile_executive_summary,
)
from memory_manager import (
    classify_event,
    compute_story_key,
    load_event_memory,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


def _event_key(event: StructuredEvent) -> str:
    """Match main.py's _event_cls_key."""
    if event.story_anchor:
        return compute_story_key(
            event.holding_id, event.event_type,
            event.story_anchor, event.period_key,
        )
    return event.title


def _load_thresholds(run_dir: str) -> SelectionThresholds:
    path = os.path.join(run_dir, "run_config.json")
    if not os.path.exists(path):
        return SelectionThresholds()
    with open(path) as f:
        rc = json.load(f)
    t = rc.get("thresholds", {})
    return SelectionThresholds(
        min_materiality=t.get("min_materiality", 0.4),
        min_confidence=t.get("min_confidence", 0.3),
        suppress_duplicates=t.get("suppress_duplicates", True),
    )


def _process_raw(
    holding_id: str,
    raw_text: str,
    config,
    event_memory: dict,
    thresholds: SelectionThresholds,
) -> HoldingResult | None:
    """Parse, classify, and select events. Returns HoldingResult or None."""
    parsed = parse_response(raw_text, holding_id)
    for err in parsed.parse_errors:
        log.warning("  [%s] parse warning: %s", config.holding_name, err)

    if not parsed.events:
        log.info("[%s] No parseable events.", config.holding_name)
        return None

    classifications = {
        _event_key(ev): classify_event(ev, event_memory) for ev in parsed.events
    }
    selected, _ = select_events(parsed.events, config, classifications, thresholds)
    if not selected:
        log.info("[%s] No events selected after thresholds.", config.holding_name)
        return None

    markdown = parsed.markdown if parsed.markdown else raw_text
    log.info(
        "[%s] %d/%d events selected",
        config.holding_name, len(selected), len(parsed.events),
    )
    return HoldingResult(config, selected, markdown)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--portfolio", default="portfolio_combined.json")
    ap.add_argument("--event-memory", default="event_memory.json")
    ap.add_argument("--send", action="store_true", help="Email memos via SMTP")
    args = ap.parse_args()

    run_dir = args.run_dir
    if not os.path.isdir(run_dir):
        log.error("Run dir does not exist: %s", run_dir)
        sys.exit(1)

    manifest_path = os.path.join(run_dir, "run_manifest.json")
    with open(manifest_path) as f:
        manifest = json.load(f)

    batch_holdings = {
        hid for hid, d in manifest["holdings"].items()
        if d["status"] in ("screened_material", "triage_done")
    }
    log.info("Manifest has %d batch-bound holdings", len(batch_holdings))

    _, configs = load_portfolio(args.portfolio)
    config_map = {c.holding_id: c for c in configs}
    total_holdings = len(configs)

    client = anthropic.Anthropic()
    log.info("Retrieving batch %s...", args.batch_id)
    batch = client.messages.batches.retrieve(args.batch_id)
    counts = batch.request_counts
    log.info(
        "Batch status: %s [succeeded=%d errored=%d expired=%d]",
        batch.processing_status, counts.succeeded, counts.errored, counts.expired,
    )
    if batch.processing_status != "ended":
        log.error("Batch not ended. Aborting.")
        sys.exit(1)

    raw_results = collect_batch_results(client, args.batch_id)
    log.info("Fetched %d batch results", len(raw_results))

    event_memory = load_event_memory(args.event_memory) if os.path.exists(args.event_memory) else {"last_run": None, "holdings": {}}
    thresholds = _load_thresholds(run_dir)
    log.info(
        "Thresholds: min_mat=%.2f min_conf=%.2f suppress_dups=%s",
        thresholds.min_materiality, thresholds.min_confidence,
        thresholds.suppress_duplicates,
    )

    os.makedirs(os.path.join(run_dir, "raw_responses"), exist_ok=True)
    results: dict[str, list[HoldingResult]] = {}
    processed = 0
    skipped_no_material = 0
    errored = 0

    for holding_id, raw in raw_results.items():
        if holding_id not in config_map:
            log.warning("Unknown holding_id in batch (skipped): %s", holding_id)
            continue
        config = config_map[holding_id]

        if isinstance(raw, str):
            log.error("[%s] batch error: %s", config.holding_name, raw)
            errored += 1
            continue

        raw_path = os.path.join(run_dir, "raw_responses", f"{holding_id}.txt")
        with open(raw_path, "w", encoding="utf-8") as f:
            f.write(raw.text)

        if raw.no_material:
            log.info("[%s] No material developments.", config.holding_name)
            skipped_no_material += 1
            continue

        hr = _process_raw(holding_id, raw.text, config, event_memory, thresholds)
        if hr is None:
            continue
        results.setdefault(config.asset_type_label, []).append(hr)
        processed += 1

    log.info(
        "Recovery summary: %d with selected events, %d no-material, %d errored",
        processed, skipped_no_material, errored,
    )

    if not results:
        log.error("No holdings produced material events. Nothing to send.")
        sys.exit(2)

    team_md = compile_team_memo(results, total_holdings=total_holdings)
    exec_md = compile_executive_summary(results, total_holdings=total_holdings)

    team_path = os.path.join(run_dir, "memo_output.md")
    with open(team_path, "w", encoding="utf-8") as f:
        f.write(team_md)
    exec_path = os.path.join(run_dir, "memo_output_executive.md")
    with open(exec_path, "w", encoding="utf-8") as f:
        f.write(exec_md)
    log.info("Wrote %s", team_path)
    log.info("Wrote %s", exec_path)

    save_pdfs(exec_md, team_md, output_dir=run_dir)

    if args.send:
        smtp_pw = os.environ.get("SMTP_PASSWORD")
        from_email = os.environ.get("MEMO_FROM_EMAIL")
        recipients_raw = os.environ.get("MEMO_RECIPIENTS", "")
        recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]
        if not (smtp_pw and from_email and recipients):
            log.error(
                "--send needs SMTP_PASSWORD, MEMO_FROM_EMAIL, MEMO_RECIPIENTS env vars"
            )
            sys.exit(3)
        send_memos(exec_md, team_md, smtp_pw, from_email, recipients)
        log.info("Memos sent to %d recipient(s).", len(recipients))
    else:
        log.info("--send not set; memos saved but not emailed.")


if __name__ == "__main__":
    main()
