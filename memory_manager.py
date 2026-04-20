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
import tempfile
from datetime import datetime, timedelta

from event_parser import StructuredEvent, WatchTrigger

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Stage ladders — lifecycle progressions for high-repetition event types
# ---------------------------------------------------------------------------
STAGE_LADDERS: dict[str, list[str]] = {
    "earnings": ["guidance", "prelim", "reported", "revised", "restated"],
    "executive_change": ["rumored", "announced", "effective", "departed"],
    "litigation": ["filed", "hearing", "ruling", "appeal", "settled", "closed"],
    "financing": ["rumored", "announced", "priced", "closed"],
    "m_and_a": ["rumored", "announced", "regulatory_review", "closed", "terminated"],
    "regulatory_action": ["investigation", "proposed", "filed", "ruling", "settled"],
}

# Event types that recur on a calendar cadence — period_key is required for
# accurate dedup. Without it, Q1 and Q2 of the same story hash identically.
PERIODIC_EVENT_TYPES: set[str] = {
    "earnings", "dividend", "distribution", "quarterly_update", "annual_report",
}


# ---------------------------------------------------------------------------
# Atomic JSON writer (shared by all memory save functions)
# ---------------------------------------------------------------------------
def atomic_write_json(path: str, payload, *, tmp_prefix: str = ".memory.") -> None:
    """Write JSON via tempfile + os.replace so a crashed write cannot leave a
    half-written, unreadable memory file behind. Safe on Windows and POSIX.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=tmp_prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# Event fingerprinting — story-key based (primary) + legacy title hash (fallback)
# ---------------------------------------------------------------------------
def compute_story_key(
    holding_id: str, event_type: str, story_anchor: str, period_key: str
) -> str:
    """
    Compute a stable story key for dedup using structured anchor fields.
    Returns a 16-char hex digest. The key is deterministic for the same
    underlying story regardless of how the LLM phrases the title.
    """
    anchor = story_anchor.lower().strip() if story_anchor else ""
    period = period_key.lower().strip() if period_key else "undated"
    raw = f"{holding_id}|{event_type}|{anchor}|{period}"
    return hashlib.md5(raw.encode()).hexdigest()[:16]


def compute_fingerprint(
    holding_id: str, event_type: str, title: str, event_date: str | None
) -> str:
    """
    Legacy fingerprint for backward compatibility with old event_memory entries.
    Uses holding_id + event_type + normalized title + date bucket (YYYY-MM).
    """
    normalized_title = title.lower().strip()[:80]
    date_bucket = event_date[:7] if event_date else "undated"
    raw = f"{holding_id}|{event_type}|{normalized_title}|{date_bucket}"
    return hashlib.md5(raw.encode()).hexdigest()[:16]


def _compare_stages(event_type: str, new_stage: str, stored_stage: str) -> str:
    """
    Compare two stages within a ladder.
    Returns: "duplicate" (same or lower), "escalation" (higher), "update" (off-ladder change).
    If event_type has no ladder or stages are empty, returns "unknown" to signal
    the caller should fall back to status-based comparison.
    """
    ladder = STAGE_LADDERS.get(event_type)
    if not ladder or not new_stage or not stored_stage:
        return "unknown"

    new_lower = new_stage.lower().strip()
    stored_lower = stored_stage.lower().strip()

    if new_lower == stored_lower:
        return "duplicate"

    new_idx = None
    stored_idx = None
    for i, s in enumerate(ladder):
        if s == new_lower:
            new_idx = i
        if s == stored_lower:
            stored_idx = i

    if new_idx is not None and stored_idx is not None:
        return "escalation" if new_idx > stored_idx else "duplicate"

    # One or both stages not in ladder — treat as update
    return "update"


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
    """Atomically write event memory to JSON file."""
    atomic_write_json(path, memory, tmp_prefix=".event_memory.")
    log.info("Event memory saved to %s", path)


def classify_event(
    event: StructuredEvent, event_memory: dict
) -> str:
    """
    Classify an event against existing memory.
    Returns: "new", "duplicate", "update", or "escalation".

    Primary lookup uses story_key (stable across LLM runs).
    Falls back to legacy fingerprint for old memory entries without story_key.
    """
    holding_events = (
        event_memory.get("holdings", {})
        .get(event.holding_id, {})
        .get("events", [])
    )

    if not holding_events:
        return "new"

    # Primary: match by story_key (if event has anchor fields)
    has_anchor = bool(event.story_anchor)
    if has_anchor:
        # Periodic event types require period_key for accurate dedup —
        # without it, distinct periods (Q1 vs Q2) hash identically.
        if event.event_type in PERIODIC_EVENT_TYPES and not (event.period_key or "").strip():
            log.warning(
                "[%s] Periodic event type '%s' missing period_key — treating as new",
                event.holding_id, event.event_type,
            )
        else:
            story_key = compute_story_key(
                event.holding_id, event.event_type, event.story_anchor, event.period_key
            )
            for stored in holding_events:
                if stored.get("story_key") == story_key:
                    return _classify_against_stored(event, stored)

    # Fallback: match by legacy fingerprint
    fingerprint = compute_fingerprint(
        event.holding_id, event.event_type, event.title, event.event_date
    )
    for stored in holding_events:
        if stored.get("fingerprint") == fingerprint:
            return _classify_against_stored(event, stored)

    return "new"


def _classify_against_stored(event: StructuredEvent, stored: dict) -> str:
    """Compare an incoming event against a stored memory entry."""
    # Try stage-ladder comparison first
    stage_result = _compare_stages(
        event.event_type, event.stage, stored.get("stage", "")
    )
    if stage_result != "unknown":
        return stage_result

    # Fall back to status-based comparison
    stored_status = stored.get("status", "new")
    if event.status == "escalated" and stored_status != "escalated":
        return "escalation"
    if event.status != stored_status:
        return "update"
    return "duplicate"


def update_event_memory(
    event_memory: dict,
    holding_id: str,
    events: list[StructuredEvent],
    classifications: dict[str, str],
    included_keys: set[str] | None = None,
):
    """
    Update event memory with new/updated events from this run.
    classifications: {story_key_or_title: classification_string}
    included_keys: set of story keys that were actually rendered into the memo
    """
    today = datetime.now().strftime("%Y-%m-%d")

    holding_entry = event_memory.setdefault("holdings", {}).setdefault(
        holding_id, {"events": []}
    )
    stored_events = holding_entry["events"]

    # Build lookup indices for fast matching
    sk_index = {}  # story_key → index
    fp_index = {}  # fingerprint → index
    for i, e in enumerate(stored_events):
        if e.get("story_key"):
            sk_index[e["story_key"]] = i
        if e.get("fingerprint"):
            fp_index[e["fingerprint"]] = i

    for event in events:
        # Compute both keys
        has_anchor = bool(event.story_anchor)
        story_key = (
            compute_story_key(
                event.holding_id, event.event_type,
                event.story_anchor, event.period_key,
            )
            if has_anchor else None
        )
        fingerprint = compute_fingerprint(
            event.holding_id, event.event_type, event.title, event.event_date
        )

        # Determine classification key (story_key if available, else title for legacy)
        cls_key = story_key if story_key else event.title
        classification = classifications.get(cls_key, "new")

        # Find existing entry: story_key match first, then fingerprint fallback
        existing_idx = None
        if story_key and story_key in sk_index:
            existing_idx = sk_index[story_key]
        elif fingerprint in fp_index:
            existing_idx = fp_index[fingerprint]

        is_included = included_keys and cls_key in included_keys

        if existing_idx is not None:
            # Update existing entry
            stored = stored_events[existing_idx]
            stored["last_seen_at"] = today
            stored["status"] = event.status
            stored["memo_appearances"] = stored.get("memo_appearances", 0) + 1
            # Backfill story_key and stage on old entries
            if story_key and not stored.get("story_key"):
                stored["story_key"] = story_key
            if event.stage:
                stored["stage"] = event.stage
            if is_included:
                stored["last_included_at"] = today
            if event.sources:
                existing_urls = set(stored.get("source_urls", []))
                for s in event.sources:
                    if s.url:
                        existing_urls.add(s.url)
                stored["source_urls"] = list(existing_urls)
        else:
            # Add new entry
            new_entry = {
                "fingerprint": fingerprint,
                "title": event.title,
                "event_type": event.event_type,
                "first_seen_at": today,
                "last_seen_at": today,
                "status": event.status,
                "source_urls": [s.url for s in event.sources if s.url],
                "memo_appearances": 1 if classification != "duplicate" else 0,
            }
            if story_key:
                new_entry["story_key"] = story_key
                new_entry["story_anchor"] = event.story_anchor
                new_entry["period_key"] = event.period_key
            if event.stage:
                new_entry["stage"] = event.stage
            if is_included:
                new_entry["last_included_at"] = today
            stored_events.append(new_entry)
            # Update indices
            new_idx = len(stored_events) - 1
            if story_key:
                sk_index[story_key] = new_idx
            fp_index[fingerprint] = new_idx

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
    """Atomically write legacy memory to JSON file."""
    atomic_write_json(path, memory, tmp_prefix=".memo_memory.")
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
    """Atomically write watch triggers to JSON file."""
    atomic_write_json(path, triggers, tmp_prefix=".watch_triggers.")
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


def match_triggers_to_events(
    active_triggers: list[dict],
    selected_events: list[StructuredEvent],
) -> list[str]:
    """Return trigger descriptions that are addressed by at least one selected event.

    Uses fuzzy substring matching: a trigger is considered addressed if any
    selected event's story_anchor or title contains a significant portion of
    the trigger description (or vice versa).
    """
    addressed = []
    for trig in active_triggers:
        desc = trig.get("description", "").lower().strip()
        if not desc:
            continue
        for ev in selected_events:
            anchor = (ev.story_anchor or "").lower()
            title = (ev.title or "").lower()
            if (
                (anchor and (anchor in desc or desc in anchor))
                or (title and (desc in title or any(w in desc for w in title.split() if len(w) > 4)))
            ):
                addressed.append(trig["description"])
                break
    return addressed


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
    Format prior events from event memory as a structured blocklist for the agent.

    Uses story_key anchors when available so the agent can reuse them for
    same-story updates. The blocklist format is a hard gate — the agent must
    not re-report blocked stories unless a stage change has occurred.
    """
    holding_data = event_memory.get("holdings", {}).get(holding_id, {})
    events = holding_data.get("events", [])

    if not events:
        return ""

    lines = [
        "EVENT BLOCKLIST — These stories are already in memory. Do NOT report them again",
        "unless you find evidence of a STAGE CHANGE (e.g., guidance→reported, announced→effective).",
        "",
        "BLOCKED:",
    ]
    for e in events:
        event_type = e.get("event_type", "?")
        anchor = e.get("story_anchor", "")
        period = e.get("period_key", "")
        title = e.get("title", "Unknown")
        stage = e.get("stage", "")
        last_seen = e.get("last_seen_at", "?")

        # Format: - [type] anchor|period "title" (stage: X, last: YYYY-MM-DD)
        anchor_display = f"{anchor}|{period}" if anchor else title
        stage_display = f"stage: {stage}, " if stage else ""
        lines.append(
            f"- [{event_type}] {anchor_display} \"{title}\" "
            f"({stage_display}last: {last_seen})"
        )

    lines.append("")
    lines.append(
        "If you find a development that advances a blocked story to a new stage, "
        "report it with the SAME story_anchor and an updated stage field. "
        "Otherwise, omit it entirely."
    )
    return "\n".join(lines)
