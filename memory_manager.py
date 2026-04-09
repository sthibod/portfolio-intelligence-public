"""
Memory manager — event-aware deduplication with legacy prompt memory as fallback.

Two memory systems:
1. Structured event memory (event_memory.json) — fingerprint-based dedup of parsed events
2. Legacy prompt memory (memo_memory.json) — one-liner injection into prompts (temporary guardrail)

Both are maintained until structured event memory proves reliable.
"""

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta

from event_parser import StructuredEvent, WatchTrigger

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Event fingerprinting
# ---------------------------------------------------------------------------
def compute_fingerprint(
    holding_id: str, event_type: str, title: str, event_date: str | None
) -> str:
    """
    Compute a simple fingerprint for event deduplication.
    Uses holding_id + event_type + normalized title + date bucket (YYYY-MM).
    """
    normalized_title = title.lower().strip()[:80]
    date_bucket = event_date[:7] if event_date else "undated"
    raw = f"{holding_id}|{event_type}|{normalized_title}|{date_bucket}"
    return hashlib.md5(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Event memory (structured)
# ---------------------------------------------------------------------------
def load_event_memory(path: str, expiry_days: int = 60) -> dict:
    """
    Load event memory from JSON file. Auto-expires old entries.
    Returns dict with structure: {"last_run": str, "holdings": {holding_id: {"events": [...]}}}
    """
    if not os.path.exists(path):
        return {"last_run": None, "holdings": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Normalize: ensure required keys exist (handles empty {} seed files)
        if "last_run" not in data or "holdings" not in data:
            data.setdefault("last_run", None)
            data.setdefault("holdings", {})
        # Expire old events
        cutoff = (datetime.now() - timedelta(days=expiry_days)).strftime("%Y-%m-%d")
        for hid, entry in data.get("holdings", {}).items():
            entry["events"] = [
                e
                for e in entry.get("events", [])
                if e.get("last_seen_at", "") >= cutoff
            ]
        return data
    except (json.JSONDecodeError, KeyError):
        log.warning("Corrupt event memory at %s — starting fresh.", path)
        return {"last_run": None, "holdings": {}}


def save_event_memory(path: str, memory: dict):
    """Write event memory to JSON file."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(memory, f, indent=2, ensure_ascii=False)
    log.info("Event memory saved to %s", path)


def classify_event(
    event: StructuredEvent, event_memory: dict
) -> str:
    """
    Classify an event against existing memory.
    Returns: "new", "duplicate", "update", or "escalation".
    """
    fingerprint = compute_fingerprint(
        event.holding_id, event.event_type, event.title, event.event_date
    )

    holding_events = (
        event_memory.get("holdings", {})
        .get(event.holding_id, {})
        .get("events", [])
    )

    for stored in holding_events:
        if stored.get("fingerprint") == fingerprint:
            stored_status = stored.get("status", "new")
            # Check for escalation
            if event.status == "escalated" and stored_status != "escalated":
                return "escalation"
            # Check for meaningful update (status changed)
            if event.status != stored_status:
                return "update"
            return "duplicate"

    return "new"


def update_event_memory(
    event_memory: dict,
    holding_id: str,
    events: list[StructuredEvent],
    classifications: dict[str, str],
):
    """
    Update event memory with new/updated events from this run.
    classifications: {event_title: classification_string}
    """
    today = datetime.now().strftime("%Y-%m-%d")

    holding_entry = event_memory.setdefault("holdings", {}).setdefault(
        holding_id, {"events": []}
    )
    stored_events = holding_entry["events"]

    # Build fingerprint index for fast lookup
    fp_index = {e.get("fingerprint"): i for i, e in enumerate(stored_events)}

    for event in events:
        fingerprint = compute_fingerprint(
            event.holding_id, event.event_type, event.title, event.event_date
        )
        classification = classifications.get(event.title, "new")

        if fingerprint in fp_index:
            # Update existing entry
            idx = fp_index[fingerprint]
            stored_events[idx]["last_seen_at"] = today
            stored_events[idx]["status"] = event.status
            stored_events[idx]["memo_appearances"] = (
                stored_events[idx].get("memo_appearances", 0) + 1
            )
            if event.sources:
                existing_urls = set(stored_events[idx].get("source_urls", []))
                for s in event.sources:
                    if s.url:
                        existing_urls.add(s.url)
                stored_events[idx]["source_urls"] = list(existing_urls)
        else:
            # Add new entry
            stored_events.append(
                {
                    "fingerprint": fingerprint,
                    "title": event.title,
                    "event_type": event.event_type,
                    "first_seen_at": today,
                    "last_seen_at": today,
                    "status": event.status,
                    "source_urls": [s.url for s in event.sources if s.url],
                    "memo_appearances": 1 if classification != "duplicate" else 0,
                }
            )

    event_memory["last_run"] = today


# ---------------------------------------------------------------------------
# Legacy prompt memory (memo_memory.json) — preserved as secondary guardrail
# ---------------------------------------------------------------------------
def load_legacy_memory(path: str, expiry_days: int = 30) -> dict:
    """Load legacy memo memory from JSON. Same format as original weekly_memo.py."""
    if not os.path.exists(path):
        return {"last_run": None, "holdings": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Normalize: ensure required keys exist (handles empty {} seed files)
        data.setdefault("last_run", None)
        data.setdefault("holdings", {})
        cutoff = (datetime.now() - timedelta(days=expiry_days)).strftime("%Y-%m-%d")
        holdings = data.get("holdings", {})
        data["holdings"] = {
            name: entry
            for name, entry in holdings.items()
            if entry.get("last_updated", "") >= cutoff
        }
        return data
    except (json.JSONDecodeError, KeyError):
        log.warning("Corrupt legacy memory at %s — starting fresh.", path)
        return {"last_run": None, "holdings": {}}


def get_prior_items(legacy_memory: dict, holding_name: str) -> list[str]:
    """Return previously reported one-liner items for a holding."""
    entry = legacy_memory.get("holdings", {}).get(holding_name)
    if entry:
        return entry.get("reported_items", [])
    return []


def update_legacy_memory(
    legacy_memory: dict, holding_name: str, new_items: list[str]
):
    """Merge new one-liner items into legacy memory for a holding."""
    today = datetime.now().strftime("%Y-%m-%d")
    existing = set(
        legacy_memory.get("holdings", {})
        .get(holding_name, {})
        .get("reported_items", [])
    )
    merged = list(existing | set(new_items))
    legacy_memory.setdefault("holdings", {})[holding_name] = {
        "last_updated": today,
        "reported_items": merged,
    }
    legacy_memory["last_run"] = today


def save_legacy_memory(path: str, memory: dict):
    """Write legacy memory to JSON file."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(memory, f, indent=2, ensure_ascii=False)
    log.info("Legacy memory saved to %s", path)


# ---------------------------------------------------------------------------
# Watch trigger memory
# ---------------------------------------------------------------------------
def load_watch_triggers(path: str) -> dict:
    """
    Load watch triggers from JSON file.
    Returns dict: {holding_id: [{"check_date", "description", "condition",
    "created_at", "status", "holding_name"}]}
    """
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, KeyError):
        log.warning("Corrupt watch triggers at %s — starting fresh.", path)
        return {}


def save_watch_triggers(path: str, triggers: dict):
    """Write watch triggers to JSON file."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(triggers, f, indent=2, ensure_ascii=False)
    log.info("Watch triggers saved to %s (%d holdings)", path, len(triggers))


def get_active_triggers(triggers: dict, holding_id: str, today: str) -> list[dict]:
    """
    Return pending triggers for a holding where check_date <= today.
    """
    holding_triggers = triggers.get(holding_id, [])
    return [
        t for t in holding_triggers
        if t.get("status") == "pending" and t.get("check_date", "") <= today
    ]


def get_all_pending_triggers(triggers: dict) -> list[dict]:
    """Return all pending triggers across all holdings, sorted by check_date."""
    all_pending = []
    for holding_id, trigger_list in triggers.items():
        for t in trigger_list:
            if t.get("status") == "pending":
                all_pending.append({**t, "holding_id": holding_id})
    all_pending.sort(key=lambda t: t.get("check_date", ""))
    return all_pending


def add_watch_triggers(
    triggers: dict,
    holding_id: str,
    holding_name: str,
    new_triggers: list[WatchTrigger],
):
    """Add new watch triggers for a holding, deduplicating by description."""
    today = datetime.now().strftime("%Y-%m-%d")
    existing = triggers.setdefault(holding_id, [])
    existing_descs = {t.get("description", "").lower() for t in existing}

    for wt in new_triggers:
        if not wt.check_date or not wt.description:
            continue
        if wt.description.lower() in existing_descs:
            continue
        existing.append({
            "check_date": wt.check_date,
            "description": wt.description,
            "condition": wt.condition,
            "holding_name": holding_name,
            "created_at": today,
            "status": "pending",
        })
        existing_descs.add(wt.description.lower())


def resolve_triggers(triggers: dict, holding_id: str, trigger_descriptions: list[str]):
    """Mark specific triggers as resolved."""
    holding_triggers = triggers.get(holding_id, [])
    desc_set = {d.lower() for d in trigger_descriptions}
    for t in holding_triggers:
        if t.get("description", "").lower() in desc_set:
            t["status"] = "resolved"
            t["resolved_at"] = datetime.now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Agent context helpers
# ---------------------------------------------------------------------------
def get_event_context_for_agent(event_memory: dict, holding_id: str) -> str:
    """
    Format prior events from event memory for injection into the agent's prompt.

    Returns a formatted string listing previously reported events with their
    fingerprints, types, dates, and statuses. This enables the agent to self-dedup
    during research rather than relying solely on post-hoc classification.
    """
    holding_data = event_memory.get("holdings", {}).get(holding_id, {})
    events = holding_data.get("events", [])

    if not events:
        return ""

    lines = [
        "PREVIOUSLY REPORTED EVENTS (from structured event memory):",
        "Do not repeat these unless there is a material UPDATE, status change, or escalation.",
        "",
    ]
    for e in events:
        date_str = e.get("first_seen_at", "?")
        last_seen = e.get("last_seen_at", "?")
        appearances = e.get("memo_appearances", 0)
        lines.append(
            f"- [{e.get('event_type', '?')}] {e.get('title', 'Unknown')} "
            f"(first: {date_str}, last: {last_seen}, appearances: {appearances}, "
            f"status: {e.get('status', 'new')})"
        )

    lines.append("")
    lines.append(
        "Focus on NEW developments not listed above. Only report a listed event "
        "again if there is a genuinely new development, status change, or escalation."
    )
    return "\n".join(lines)
