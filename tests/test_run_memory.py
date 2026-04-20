"""Tests for run_memory: staging, atomic commit, crash recovery, stale-trigger expiry."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

import pytest

from run_memory import (
    MEMORY_STAGED_FILENAME,
    MEMO_TRIGGER_FUTURE_WINDOW_DAYS,
    MEMO_TRIGGER_PAST_WINDOW_DAYS,
    MemoryPaths,
    RunMemory,
    STALE_TRIGGER_EXPIRY_DAYS,
    expire_stale_triggers,
    filter_triggers_for_memo,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _days_ago_str(n: int) -> str:
    return (datetime.now() - timedelta(days=n)).strftime("%Y-%m-%d")


def _days_from_now_str(n: int) -> str:
    return (datetime.now() + timedelta(days=n)).strftime("%Y-%m-%d")


def _make_paths(base_dir: str) -> MemoryPaths:
    return MemoryPaths(
        event_memory=os.path.join(base_dir, "event_memory.json"),
        legacy_memory=os.path.join(base_dir, "memo_memory.json"),
        watch_triggers=os.path.join(base_dir, "watch_triggers.json"),
        action_feedback=os.path.join(base_dir, "action_feedback.json"),
    )


def _write_json(path: str, payload) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


# ---------------------------------------------------------------------------
# Fresh load
# ---------------------------------------------------------------------------
class TestLoadFresh:
    def test_empty_when_no_files(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        assert rm.event_memory == {"last_run": None, "holdings": {}}
        assert rm.legacy_memory == {"last_run": None, "holdings": {}}
        assert rm.watch_triggers == {}
        assert rm.action_feedback == {"last_updated": None, "items": {}}
        assert rm.recovered_from is None

    def test_loads_from_canonical_files(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        _write_json(paths.event_memory, {"last_run": "2026-04-01", "holdings": {"H1": {"events": []}}})
        _write_json(paths.legacy_memory, {"last_run": "2026-04-01", "holdings": {}})
        _write_json(paths.watch_triggers, {"H1": []})
        _write_json(paths.action_feedback, {"last_updated": "2026-04-01", "items": {}})

        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        assert rm.event_memory["last_run"] == "2026-04-01"
        assert "H1" in rm.event_memory["holdings"]
        assert "H1" in rm.watch_triggers

    def test_empty_constructor(self, tmp_path):
        """RunMemory.empty should produce a committable container."""
        paths = _make_paths(str(tmp_path))
        rm = RunMemory.empty(paths)
        rm.commit()
        assert os.path.isfile(paths.event_memory)
        assert os.path.isfile(paths.watch_triggers)


# ---------------------------------------------------------------------------
# Prior snapshot isolation
# ---------------------------------------------------------------------------
class TestPriorSnapshot:
    def test_mutating_working_copy_does_not_change_prior(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        today = datetime.now().strftime("%Y-%m-%d")
        _write_json(
            paths.event_memory,
            {
                "last_run": "2026-04-01",
                "holdings": {
                    "H1": {"events": [{"title": "orig", "last_seen_at": today}]}
                },
            },
        )
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.watch_triggers, {})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        rm.event_memory["holdings"]["H1"]["events"].append({"title": "new"})
        rm.event_memory["holdings"]["H2"] = {"events": []}

        # Prior snapshot must be untouched
        assert len(rm.prior_event_memory["holdings"]["H1"]["events"]) == 1
        assert "H2" not in rm.prior_event_memory["holdings"]


# ---------------------------------------------------------------------------
# Atomic commit
# ---------------------------------------------------------------------------
class TestCommit:
    def test_writes_all_four_files(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        rm = RunMemory.empty(paths)

        rm.event_memory["holdings"]["H1"] = {"events": [{"title": "x"}]}
        rm.legacy_memory["holdings"]["Foo"] = {"reported_items": ["item"]}
        rm.watch_triggers["H1"] = [{"check_date": "2026-05-01", "description": "d", "status": "pending"}]
        rm.action_feedback["items"]["abc123"] = {"action_text": "do it", "status": "open"}

        rm.commit()

        with open(paths.event_memory, "r", encoding="utf-8") as f:
            assert "H1" in json.load(f)["holdings"]
        with open(paths.legacy_memory, "r", encoding="utf-8") as f:
            assert "Foo" in json.load(f)["holdings"]
        with open(paths.watch_triggers, "r", encoding="utf-8") as f:
            assert "H1" in json.load(f)
        with open(paths.action_feedback, "r", encoding="utf-8") as f:
            assert "abc123" in json.load(f)["items"]

    def test_commit_leaves_no_tempfiles(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        rm = RunMemory.empty(paths)
        rm.commit()

        leftovers = [n for n in os.listdir(tmp_path) if n.endswith(".tmp")]
        assert leftovers == []

    def test_commit_is_idempotent(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        rm = RunMemory.empty(paths)
        rm.event_memory["holdings"]["H1"] = {"events": []}
        rm.commit()
        rm.commit()  # second call should just overwrite cleanly
        with open(paths.event_memory, "r", encoding="utf-8") as f:
            assert "H1" in json.load(f)["holdings"]


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------
class TestCrashRecovery:
    def test_dump_creates_staged_file(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        run_dir = tmp_path / "runs" / "abc"
        run_dir.mkdir(parents=True)

        rm = RunMemory.empty(paths)
        rm.event_memory["holdings"]["H1"] = {"events": [{"title": "lost work"}]}

        staged_path = rm.dump_crash_recovery(str(run_dir))
        assert os.path.isfile(staged_path)
        assert os.path.basename(staged_path) == MEMORY_STAGED_FILENAME

        with open(staged_path, "r", encoding="utf-8") as f:
            staged = json.load(f)
        assert "H1" in staged["event_memory"]["holdings"]
        assert "dumped_at" in staged

    def test_auto_recover_picks_up_staged(self, tmp_path):
        """Simulate a prior crash: staged file exists, canonical files do not
        (or are stale). Next RunMemory.load() seeds from staged."""
        paths = _make_paths(str(tmp_path))
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "run_001"
        run_dir.mkdir(parents=True)

        # Stale canonical state
        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.watch_triggers, {})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        # Staged dump with work from prior failed run
        crashed = RunMemory.empty(paths)
        crashed.event_memory["holdings"]["H1"] = {"events": [{"title": "rescued"}]}
        crashed.dump_crash_recovery(str(run_dir))

        # New run loads with auto-recovery
        rm = RunMemory.load(paths, runs_dir=str(runs_dir))
        assert rm.recovered_from is not None
        assert "H1" in rm.event_memory["holdings"]
        assert rm.event_memory["holdings"]["H1"]["events"][0]["title"] == "rescued"

    def test_commit_removes_staged_after_recovery(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "run_001"
        run_dir.mkdir(parents=True)

        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.watch_triggers, {})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        prior = RunMemory.empty(paths)
        prior.event_memory["holdings"]["H1"] = {"events": []}
        staged_path = prior.dump_crash_recovery(str(run_dir))
        assert os.path.isfile(staged_path)

        rm = RunMemory.load(paths, runs_dir=str(runs_dir))
        assert rm.recovered_from == staged_path
        rm.commit()

        # After successful commit, staged file should be gone
        assert not os.path.isfile(staged_path)

    def test_falls_back_to_canonical_if_staged_corrupt(self, tmp_path, caplog):
        paths = _make_paths(str(tmp_path))
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "run_001"
        run_dir.mkdir(parents=True)

        _write_json(paths.event_memory, {"last_run": "2026-04-01", "holdings": {"CANON": {"events": []}}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.watch_triggers, {})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        # Corrupt staged file
        with open(run_dir / MEMORY_STAGED_FILENAME, "w", encoding="utf-8") as f:
            f.write("{not valid json")

        rm = RunMemory.load(paths, runs_dir=str(runs_dir))
        # Should fall back to canonical files
        assert "CANON" in rm.event_memory["holdings"]
        assert rm.recovered_from is None

    def test_picks_newest_staged_when_multiple_runs(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()

        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.watch_triggers, {})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        old_run = runs_dir / "run_001"
        old_run.mkdir()
        old_rm = RunMemory.empty(paths)
        old_rm.event_memory["holdings"]["OLD"] = {"events": []}
        old_staged = old_rm.dump_crash_recovery(str(old_run))

        # Make old file clearly older
        old_time = datetime.now().timestamp() - 86400
        os.utime(old_staged, (old_time, old_time))

        new_run = runs_dir / "run_002"
        new_run.mkdir()
        new_rm = RunMemory.empty(paths)
        new_rm.event_memory["holdings"]["NEW"] = {"events": []}
        new_rm.dump_crash_recovery(str(new_run))

        rm = RunMemory.load(paths, runs_dir=str(runs_dir))
        assert "NEW" in rm.event_memory["holdings"]
        assert "OLD" not in rm.event_memory["holdings"]


# ---------------------------------------------------------------------------
# Stale trigger expiry
# ---------------------------------------------------------------------------
class TestStaleTriggerExpiry:
    def test_old_pending_trigger_expires_at_load(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        old_date = _days_ago_str(STALE_TRIGGER_EXPIRY_DAYS + 10)
        _write_json(paths.watch_triggers, {
            "H1": [
                {"check_date": old_date, "description": "stale", "status": "pending"},
            ]
        })
        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        trig = rm.watch_triggers["H1"][0]
        assert trig["status"] == "expired"
        assert "expired_at" in trig

    def test_recent_pending_trigger_stays(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        recent = _days_ago_str(5)
        _write_json(paths.watch_triggers, {
            "H1": [
                {"check_date": recent, "description": "recent", "status": "pending"},
            ]
        })
        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        assert rm.watch_triggers["H1"][0]["status"] == "pending"

    def test_future_pending_trigger_stays(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        future = _days_from_now_str(100)
        _write_json(paths.watch_triggers, {
            "H1": [
                {"check_date": future, "description": "future", "status": "pending"},
            ]
        })
        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        assert rm.watch_triggers["H1"][0]["status"] == "pending"

    def test_resolved_trigger_not_touched(self, tmp_path):
        paths = _make_paths(str(tmp_path))
        old_date = _days_ago_str(STALE_TRIGGER_EXPIRY_DAYS + 10)
        _write_json(paths.watch_triggers, {
            "H1": [
                {"check_date": old_date, "description": "done", "status": "resolved"},
            ]
        })
        _write_json(paths.event_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.legacy_memory, {"last_run": None, "holdings": {}})
        _write_json(paths.action_feedback, {"last_updated": None, "items": {}})

        rm = RunMemory.load(paths, runs_dir=None, auto_recover=False)
        assert rm.watch_triggers["H1"][0]["status"] == "resolved"

    def test_expire_stale_triggers_returns_count(self):
        triggers = {
            "H1": [
                {"check_date": _days_ago_str(100), "status": "pending"},
                {"check_date": _days_ago_str(100), "status": "resolved"},
            ],
            "H2": [
                {"check_date": _days_ago_str(200), "status": "pending"},
                {"check_date": _days_from_now_str(30), "status": "pending"},
            ],
        }
        n = expire_stale_triggers(triggers)
        assert n == 2  # H1 pending + H2 old pending


# ---------------------------------------------------------------------------
# Memo-time trigger filter
# ---------------------------------------------------------------------------
class TestFilterTriggersForMemo:
    def test_keeps_in_window(self):
        triggers = [
            {"check_date": _days_ago_str(5), "status": "pending"},
            {"check_date": _days_from_now_str(30), "status": "pending"},
        ]
        result = filter_triggers_for_memo(triggers)
        assert len(result) == 2

    def test_drops_too_stale(self):
        triggers = [
            {"check_date": _days_ago_str(MEMO_TRIGGER_PAST_WINDOW_DAYS + 5), "status": "pending"},
        ]
        assert filter_triggers_for_memo(triggers) == []

    def test_drops_too_future(self):
        triggers = [
            {"check_date": _days_from_now_str(MEMO_TRIGGER_FUTURE_WINDOW_DAYS + 5), "status": "pending"},
        ]
        assert filter_triggers_for_memo(triggers) == []

    def test_drops_non_pending(self):
        triggers = [
            {"check_date": _days_ago_str(5), "status": "resolved"},
            {"check_date": _days_ago_str(5), "status": "expired"},
        ]
        assert filter_triggers_for_memo(triggers) == []

    def test_drops_missing_date(self):
        triggers = [
            {"check_date": "", "status": "pending"},
            {"status": "pending"},
        ]
        assert filter_triggers_for_memo(triggers) == []

    def test_respects_custom_windows(self):
        triggers = [
            {"check_date": _days_ago_str(10), "status": "pending"},
        ]
        # Tighten past window below 10 days -> should drop
        assert filter_triggers_for_memo(triggers, past_window_days=5) == []
        # Relax past window past 10 days -> should keep
        assert len(filter_triggers_for_memo(triggers, past_window_days=20)) == 1

    def test_addresses_reported_complaint(self):
        """Regression-guard: 2025 and early-2026 stale-dated pending triggers
        should not survive the filter (mimics the user-reported symptom)."""
        triggers = [
            {"check_date": "2025-11-15", "status": "pending"},
            {"check_date": "2026-01-05", "status": "pending"},
            {"check_date": _days_from_now_str(45), "status": "pending"},
        ]
        result = filter_triggers_for_memo(triggers)
        dates = [t["check_date"] for t in result]
        assert "2025-11-15" not in dates
        assert "2026-01-05" not in dates
        assert len(result) == 1
