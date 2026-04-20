"""
Action Item Feedback System
============================
Manages the round-trip workflow for action items:
  1. Pipeline generates action items → writes to action_feedback.json + action_items.xlsx
  2. User triages xlsx (status, owner, notes)
  3. Next run reads xlsx back → suppresses resolved items, injects analyst notes

Follows the same patterns as memory_manager.py for fingerprinting and I/O.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime

from memory_manager import atomic_write_json
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Routine action-item keywords — auto-skipped on first appearance
# ---------------------------------------------------------------------------
ROUTINE_KEYWORDS = [
    "audited financials",
    "annual report",
    "monthly nav",
    "quarterly nav",
    "aum figure",
    "aum update",
    "capital call notice",
    "distribution notice",
    "fund financials",
    "quarterly report",
    "annual financial",
    "nav statement",
    "nav report",
]


# ---------------------------------------------------------------------------
# Key computation
# ---------------------------------------------------------------------------
def compute_action_key(holding_id: str, action_text: str) -> str:
    """Stable hash for matching action items across runs.

    Uses the same MD5[:16] pattern as compute_fingerprint in memory_manager.py.
    """
    normalized = action_text.lower().strip()[:120]
    raw = f"{holding_id}|{normalized}"
    return hashlib.md5(raw.encode()).hexdigest()[:16]


def _is_routine(action_text: str) -> bool:
    """Check whether an action item matches routine/unnecessary keywords."""
    lower = action_text.lower()
    return any(kw in lower for kw in ROUTINE_KEYWORDS)


# ---------------------------------------------------------------------------
# JSON I/O
# ---------------------------------------------------------------------------
def load_action_feedback(path: str) -> dict:
    """Load action_feedback.json. Returns empty structure if missing/corrupt."""
    if not os.path.exists(path):
        return {"last_updated": None, "items": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or "items" not in data:
            return {"last_updated": None, "items": {}}
        return data
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Failed to load action feedback from %s: %s", path, exc)
        return {"last_updated": None, "items": {}}


def save_action_feedback(path: str, feedback: dict) -> None:
    """Atomically persist action_feedback.json."""
    feedback["last_updated"] = datetime.now().strftime("%Y-%m-%d")
    atomic_write_json(path, feedback, tmp_prefix=".action_feedback.")
    log.info("Action feedback saved to %s (%d items)", path, len(feedback.get("items", {})))


# ---------------------------------------------------------------------------
# Collection — gather action items from pipeline results
# ---------------------------------------------------------------------------
def collect_action_items(results: dict) -> list[dict]:
    """Gather action items from both markdown extraction and structured events.

    Args:
        results: {asset_type_label: [HoldingResult, ...]}

    Returns:
        List of dicts with: holding_id, holding_name, action_text, source, event_title
    """
    from memo_renderer import extract_action_items_raw

    collected = []
    for _label, entries in results.items():
        for hr in entries:
            # Source 1: Markdown action items
            for holding_id, raw_text in extract_action_items_raw(
                hr.markdown, hr.config.holding_id
            ):
                collected.append({
                    "holding_id": holding_id,
                    "holding_name": hr.config.holding_name,
                    "action_text": raw_text,
                    "source": "markdown",
                    "event_title": None,
                })

            # Source 2: Structured event recommended_action
            for ev in hr.selected_events:
                if not ev.recommended_action:
                    continue
                collected.append({
                    "holding_id": hr.config.holding_id,
                    "holding_name": hr.config.holding_name,
                    "action_text": ev.recommended_action,
                    "source": "event",
                    "event_title": ev.title,
                })

    return collected


# ---------------------------------------------------------------------------
# Merge — upsert collected items into feedback, preserving user edits
# ---------------------------------------------------------------------------
def merge_feedback(feedback: dict, collected: list[dict]) -> dict:
    """Merge newly collected action items into the feedback store.

    New items get status="open" (or "skip" if routine).
    Existing items preserve user-owned fields (status, owner, notes).
    """
    today = datetime.now().strftime("%Y-%m-%d")

    for item in collected:
        key = compute_action_key(item["holding_id"], item["action_text"])

        if key in feedback["items"]:
            # Existing item — only update last_seen
            feedback["items"][key]["last_seen_run"] = today
        else:
            # New item
            status = "skip" if _is_routine(item["action_text"]) else "open"
            feedback["items"][key] = {
                "holding_id": item["holding_id"],
                "holding_name": item["holding_name"],
                "action_text": item["action_text"],
                "source": item["source"],
                "event_title": item.get("event_title"),
                "status": status,
                "owner": "",
                "notes": "",
                "created_date": today,
                "resolved_date": None,
                "last_seen_run": today,
            }

    return feedback


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------
_TERMINAL_STATUSES = ("resolved", "skip", "closed", "done", "complete", "completed")


def get_suppressed_keys(feedback: dict) -> set[str]:
    """Return item keys in any terminal status (resolved, skip, legacy
    'closed'/'done'/'complete'/'completed').
    """
    return {
        key
        for key, item in feedback.get("items", {}).items()
        if item.get("status") in _TERMINAL_STATUSES
    }


def get_notes_by_holding(feedback: dict) -> dict[str, list[str]]:
    """Return {holding_id: [note, ...]} for items with non-empty notes.

    Excludes items with status='skip' (those are dismissed, notes not relevant).
    """
    notes: dict[str, list[str]] = {}
    for item in feedback.get("items", {}).values():
        if item.get("notes") and item.get("status") != "skip":
            notes.setdefault(item["holding_id"], []).append(item["notes"])
    return notes


# ---------------------------------------------------------------------------
# Excel generation
# ---------------------------------------------------------------------------
_COLUMNS = [
    ("Holding", 30),
    ("Action", 80),
    ("Source", 10),
    ("Status", 10),
    ("Owner", 15),
    ("Notes", 50),
    ("Date Added", 12),
    ("Event Title", 50),
    ("Item Key", 18),
]

_HEADER_FONT = Font(bold=True)
_HEADER_FILL = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
_OPEN_FILL = PatternFill(start_color="FFFFCC", end_color="FFFFCC", fill_type="solid")
_SKIP_FONT = Font(color="999999")


def generate_action_xlsx(feedback: dict, output_path: str) -> None:
    """Write action items to an Excel checklist."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Action Items"

    # Header row
    for col_idx, (name, width) in enumerate(_COLUMNS, 1):
        cell = ws.cell(row=1, column=col_idx, value=name)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # Data validation for Status column
    status_dv = DataValidation(
        type="list",
        formula1='"open,resolved,skip"',
        allow_blank=False,
    )
    status_dv.error = "Please select: open, resolved, or skip"
    status_dv.errorTitle = "Invalid status"
    ws.add_data_validation(status_dv)

    # Sort items: holding name, then created date
    sorted_items = sorted(
        feedback.get("items", {}).items(),
        key=lambda kv: (kv[1].get("holding_name", ""), kv[1].get("created_date", "")),
    )

    for row_idx, (key, item) in enumerate(sorted_items, 2):
        values = [
            item.get("holding_name", ""),
            item.get("action_text", ""),
            item.get("source", ""),
            item.get("status", "open"),
            item.get("owner", ""),
            item.get("notes", ""),
            item.get("created_date", ""),
            item.get("event_title", "") or "",
            key,
        ]
        for col_idx, val in enumerate(values, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.alignment = Alignment(wrap_text=True, vertical="top")

        # Apply status dropdown
        status_cell = ws.cell(row=row_idx, column=4)
        status_dv.add(status_cell)

        # Visual cues
        status = item.get("status", "open")
        if status == "open":
            for col_idx in range(1, len(_COLUMNS) + 1):
                ws.cell(row=row_idx, column=col_idx).fill = _OPEN_FILL
        elif status == "skip":
            for col_idx in range(1, len(_COLUMNS) + 1):
                ws.cell(row=row_idx, column=col_idx).font = _SKIP_FONT

    # Freeze header row
    ws.freeze_panes = "A2"

    # Auto-filter
    ws.auto_filter.ref = ws.dimensions

    wb.save(output_path)
    log.info("Action items xlsx: %s (%d items)", output_path, len(sorted_items))


# ---------------------------------------------------------------------------
# Excel round-trip — read user edits back
# ---------------------------------------------------------------------------
def read_action_xlsx(xlsx_path: str) -> dict[str, dict]:
    """Parse user-edited xlsx back into {item_key: {status, owner, notes}}.

    Returns empty dict on parse failure (pipeline continues with stale feedback).
    """
    try:
        wb = load_workbook(xlsx_path, read_only=True, data_only=True)
        ws = wb.active

        # Find column indices from header row
        header = {
            cell.value.strip().lower() if cell.value else "": cell.column - 1
            for cell in ws[1]
        }
        key_col = header.get("item key")
        status_col = header.get("status")
        owner_col = header.get("owner")
        notes_col = header.get("notes")

        if key_col is None:
            log.warning("action_items.xlsx missing 'Item Key' column — skipping")
            wb.close()
            return {}

        edits = {}
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or key_col >= len(row):
                continue
            item_key = row[key_col]
            if not item_key or not isinstance(item_key, str):
                continue

            edits[item_key.strip()] = {
                "status": (row[status_col].strip().lower() if status_col is not None and status_col < len(row) and row[status_col] else "open"),
                "owner": (str(row[owner_col]).strip() if owner_col is not None and owner_col < len(row) and row[owner_col] else ""),
                "notes": (str(row[notes_col]).strip() if notes_col is not None and notes_col < len(row) and row[notes_col] else ""),
            }

        wb.close()
        log.info("Read %d items from %s", len(edits), xlsx_path)
        return edits

    except Exception as exc:
        log.warning("Failed to read action_items.xlsx: %s — continuing with stale feedback", exc)
        return {}
