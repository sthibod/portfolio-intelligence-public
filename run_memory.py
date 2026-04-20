"""
Run memory: staging container for the four memory files during a pipeline run.

Wraps event memory, legacy prompt memory, watch triggers, and action feedback
so they load, mutate, and commit as one unit. On successful run completion,
commit() atomically writes all four files. On exception, dump_crash_recovery()
writes the staged state into the run directory so the next run can resume
without losing updates accumulated mid-run.

Also enforces stale-trigger expiry at load: any pending watch trigger whose
check_date is more than STALE_TRIGGER_EXPIRY_DAYS in the past gets marked
'expired' so ancient items stop piling up in the memo. A separate memo-time
filter (filter_triggers_for_memo) hides any trigger outside the display
window even if it is still pending.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from memory_manager import (
    atomic_write_json,
    load_event_memory,
    load_legacy_memory,
    load_watch_triggers,
    save_event_memory,
    save_legacy_memory,
    save_watch_triggers,
)
from action_feedback import load_action_feedback, save_action_feedback

log = logging.getLogger(__name__)


MEMORY_STAGED_FILENAME = "memory_staged.json"

# Watch trigger lifecycle
STALE_TRIGGER_EXPIRY_DAYS = 60   # pending triggers older than this -> 'expired' at load

# Memo display window: past window addresses the stale-trigger complaint;
# future window is generous to avoid hiding legitimate long-dated items.
MEMO_TRIGGER_PAST_WINDOW_DAYS = 30
MEMO_TRIGGER_FUTURE_WINDOW_DAYS = 730


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _find_latest_staged(runs_dir: str) -> Optional[str]:
    """Return the newest staged crash-recovery file under runs_dir, or None."""
    if not os.path.isdir(runs_dir):
        return None
    candidates = []
    for name in os.listdir(runs_dir):
        run_path = os.path.join(runs_dir, name)
        if not os.path.isdir(run_path):
            continue
        staged = os.path.join(run_path, MEMORY_STAGED_FILENAME)
        if os.path.isfile(staged):
            candidates.append((os.path.getmtime(staged), staged))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


def expire_stale_triggers(
    triggers: dict,
    cutoff_days: int = STALE_TRIGGER_EXPIRY_DAYS,
) -> int:
    """Mark pending triggers whose check_date is more than cutoff_days past
    as 'expired'. Returns the count of triggers changed.
    """
    cutoff = (datetime.now() - timedelta(days=cutoff_days)).strftime("%Y-%m-%d")
    today = _today_str()
    changed = 0
    for trigger_list in triggers.values():
        for t in trigger_list:
            if (
                t.get("status") == "pending"
                and t.get("check_date", "") < cutoff
            ):
                t["status"] = "expired"
                t["expired_at"] = today
                changed += 1
    return changed


def filter_triggers_for_memo(
    triggers: list[dict],
    past_window_days: int = MEMO_TRIGGER_PAST_WINDOW_DAYS,
    future_window_days: int = MEMO_TRIGGER_FUTURE_WINDOW_DAYS,
) -> list[dict]:
    """Return only pending triggers whose check_date is inside the memo window.

    Hides triggers that are too stale (> past_window_days days in the past) or
    too far in the future (> future_window_days days ahead). Also drops any
    trigger missing a check_date or whose status is no longer 'pending'.
    """
    today = datetime.now()
    past_cutoff = (today - timedelta(days=past_window_days)).strftime("%Y-%m-%d")
    future_cutoff = (today + timedelta(days=future_window_days)).strftime("%Y-%m-%d")
    out = []
    for t in triggers:
        check_date = t.get("check_date", "")
        if not check_date:
            continue
        if t.get("status", "pending") != "pending":
            continue
        if check_date < past_cutoff or check_date > future_cutoff:
            continue
        out.append(t)
    return out


# ---------------------------------------------------------------------------
# Paths + container
# ---------------------------------------------------------------------------
@dataclass
class MemoryPaths:
    event_memory: str
    legacy_memory: str
    watch_triggers: str
    action_feedback: str


@dataclass
class RunMemory:
    """Mutable staging container for the four memory dicts.

    Working copies (event_memory, legacy_memory, watch_triggers,
    action_feedback) are mutated by the existing update_* helpers throughout
    the pipeline. Frozen prior_* snapshots are taken at construction so the
    agent pass can classify against pre-triage memory.
    """

    event_memory: dict
    legacy_memory: dict
    watch_triggers: dict
    action_feedback: dict
    prior_event_memory: dict
    prior_legacy_memory: dict
    prior_watch_triggers: dict
    prior_action_feedback: dict
    paths: MemoryPaths
    recovered_from: Optional[str] = None

    # -- construction -------------------------------------------------------
    @classmethod
    def _build(
        cls,
        event_memory: dict,
        legacy_memory: dict,
        watch_triggers: dict,
        action_feedback: dict,
        paths: MemoryPaths,
        recovered_from: Optional[str] = None,
    ) -> "RunMemory":
        expired = expire_stale_triggers(watch_triggers)
        if expired:
            log.info(
                "Expired %d stale watch triggers (> %d days past check_date).",
                expired, STALE_TRIGGER_EXPIRY_DAYS,
            )
        return cls(
            event_memory=event_memory,
            legacy_memory=legacy_memory,
            watch_triggers=watch_triggers,
            action_feedback=action_feedback,
            prior_event_memory=copy.deepcopy(event_memory),
            prior_legacy_memory=copy.deepcopy(legacy_memory),
            prior_watch_triggers=copy.deepcopy(watch_triggers),
            prior_action_feedback=copy.deepcopy(action_feedback),
            paths=paths,
            recovered_from=recovered_from,
        )

    @classmethod
    def load(
        cls,
        paths: MemoryPaths,
        runs_dir: Optional[str] = None,
        auto_recover: bool = True,
    ) -> "RunMemory":
        """Load from canonical files, auto-recovering a prior crash dump if one
        exists under runs_dir.

        The staged file is consumed (read, kept on disk until commit() removes
        it). If the staged file is corrupt, fall back to canonical files.
        """
        staged_path = None
        if auto_recover and runs_dir:
            staged_path = _find_latest_staged(runs_dir)

        if staged_path:
            try:
                with open(staged_path, "r", encoding="utf-8") as f:
                    staged = json.load(f)
                log.info("Auto-recovering staged memory from %s", staged_path)
                return cls._build(
                    event_memory=staged.get(
                        "event_memory", {"last_run": None, "holdings": {}}
                    ),
                    legacy_memory=staged.get(
                        "legacy_memory", {"last_run": None, "holdings": {}}
                    ),
                    watch_triggers=staged.get("watch_triggers", {}),
                    action_feedback=staged.get(
                        "action_feedback", {"last_updated": None, "items": {}}
                    ),
                    paths=paths,
                    recovered_from=staged_path,
                )
            except (json.JSONDecodeError, OSError) as exc:
                log.warning(
                    "Failed to load staged memory from %s (%s); "
                    "falling back to canonical files.",
                    staged_path, exc,
                )

        return cls._build(
            event_memory=load_event_memory(paths.event_memory),
            legacy_memory=load_legacy_memory(paths.legacy_memory),
            watch_triggers=load_watch_triggers(paths.watch_triggers),
            action_feedback=load_action_feedback(paths.action_feedback),
            paths=paths,
        )

    @classmethod
    def empty(cls, paths: MemoryPaths) -> "RunMemory":
        """Construct an empty RunMemory for --no-memory runs."""
        return cls._build(
            event_memory={"last_run": None, "holdings": {}},
            legacy_memory={"last_run": None, "holdings": {}},
            watch_triggers={},
            action_feedback={"last_updated": None, "items": {}},
            paths=paths,
        )

    # -- persistence --------------------------------------------------------
    def commit(self) -> None:
        """Atomically write all four memory files. On success, remove any
        staged recovery file (its contents are now canonical)."""
        save_event_memory(self.paths.event_memory, self.event_memory)
        save_legacy_memory(self.paths.legacy_memory, self.legacy_memory)
        save_watch_triggers(self.paths.watch_triggers, self.watch_triggers)
        save_action_feedback(self.paths.action_feedback, self.action_feedback)

        if self.recovered_from and os.path.exists(self.recovered_from):
            try:
                os.remove(self.recovered_from)
                log.info(
                    "Removed staged recovery file %s after successful commit.",
                    self.recovered_from,
                )
            except OSError as exc:
                log.warning(
                    "Failed to remove staged file %s: %s",
                    self.recovered_from, exc,
                )

    def dump_crash_recovery(self, run_dir: str) -> str:
        """Atomically write staged state to run_dir/memory_staged.json.

        Returns the path written. Caller should call this on exception before
        propagating so the next run can auto-recover the in-memory updates.
        """
        os.makedirs(run_dir, exist_ok=True)
        path = os.path.join(run_dir, MEMORY_STAGED_FILENAME)
        payload = {
            "dumped_at": datetime.now().isoformat(timespec="seconds"),
            "event_memory": self.event_memory,
            "legacy_memory": self.legacy_memory,
            "watch_triggers": self.watch_triggers,
            "action_feedback": self.action_feedback,
        }
        atomic_write_json(path, payload, tmp_prefix=".memory_staged.")
        log.info("Staged memory dumped to %s for crash recovery.", path)
        return path
