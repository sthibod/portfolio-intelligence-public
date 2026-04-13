"""Tests for memory_manager — dedup, classification, memory lifecycle."""

import pytest
from datetime import datetime, timedelta
from conftest import make_event, make_event_memory
from memory_manager import (
    compute_story_key,
    compute_fingerprint,
    classify_event,
    update_event_memory,
    match_triggers_to_events,
    load_event_memory,
    PERIODIC_EVENT_TYPES,
)


# ---------------------------------------------------------------------------
# compute_story_key
# ---------------------------------------------------------------------------
class TestComputeStoryKey:
    def test_deterministic(self):
        k1 = compute_story_key("H1", "earnings", "PLTR", "Q1-2026")
        k2 = compute_story_key("H1", "earnings", "PLTR", "Q1-2026")
        assert k1 == k2

    def test_different_periods_differ(self):
        k1 = compute_story_key("H1", "earnings", "PLTR", "Q1-2026")
        k2 = compute_story_key("H1", "earnings", "PLTR", "Q2-2026")
        assert k1 != k2

    def test_case_insensitive(self):
        k1 = compute_story_key("H1", "earnings", "PLTR", "Q1-2026")
        k2 = compute_story_key("H1", "earnings", "pltr", "q1-2026")
        assert k1 == k2

    def test_empty_period_defaults_to_undated(self):
        k1 = compute_story_key("H1", "litigation", "sec-v-acme", "")
        k2 = compute_story_key("H1", "litigation", "sec-v-acme", "")
        assert k1 == k2
        # And it's 16 hex chars
        assert len(k1) == 16

    def test_16_char_hex(self):
        k = compute_story_key("H1", "earnings", "PLTR", "Q1-2026")
        assert len(k) == 16
        int(k, 16)  # should not raise


# ---------------------------------------------------------------------------
# compute_fingerprint
# ---------------------------------------------------------------------------
class TestComputeFingerprint:
    def test_deterministic(self):
        f1 = compute_fingerprint("H1", "earnings", "Q1 Earnings Beat", "2026-04-10")
        f2 = compute_fingerprint("H1", "earnings", "Q1 Earnings Beat", "2026-04-10")
        assert f1 == f2

    def test_date_buckets_by_month(self):
        f1 = compute_fingerprint("H1", "earnings", "Title", "2026-04-01")
        f2 = compute_fingerprint("H1", "earnings", "Title", "2026-04-28")
        assert f1 == f2  # same month bucket

    def test_different_months_differ(self):
        f1 = compute_fingerprint("H1", "earnings", "Title", "2026-04-01")
        f2 = compute_fingerprint("H1", "earnings", "Title", "2026-05-01")
        assert f1 != f2


# ---------------------------------------------------------------------------
# classify_event
# ---------------------------------------------------------------------------
class TestClassifyEvent:
    def test_new_event_no_memory(self):
        ev = make_event(story_anchor="PLTR", period_key="Q1-2026")
        mem = make_event_memory()
        assert classify_event(ev, mem) == "new"

    def test_duplicate_by_story_key(self):
        ev = make_event(
            story_anchor="PLTR", period_key="Q1-2026",
            event_type="earnings", stage="reported",
        )
        story_key = compute_story_key("TEST_001", "earnings", "PLTR", "Q1-2026")
        mem = make_event_memory({
            "TEST_001": [{
                "story_key": story_key,
                "fingerprint": "old_fp",
                "title": "Old title",
                "event_type": "earnings",
                "stage": "reported",
                "first_seen_at": "2026-04-01",
                "last_seen_at": "2026-04-06",
                "status": "new",
            }]
        })
        assert classify_event(ev, mem) == "duplicate"

    def test_escalation_by_stage_ladder(self):
        ev = make_event(
            story_anchor="sec-v-acme",
            event_type="litigation",
            stage="ruling",
        )
        story_key = compute_story_key("TEST_001", "litigation", "sec-v-acme", "")
        mem = make_event_memory({
            "TEST_001": [{
                "story_key": story_key,
                "fingerprint": "old_fp",
                "title": "SEC v Acme",
                "event_type": "litigation",
                "stage": "filed",
                "first_seen_at": "2026-03-01",
                "last_seen_at": "2026-04-01",
                "status": "new",
            }]
        })
        assert classify_event(ev, mem) == "escalation"

    def test_periodic_event_missing_period_key_treated_as_new(self):
        """M1 fix: periodic event types without period_key should not match
        prior entries — always classified as new."""
        ev = make_event(
            story_anchor="PLTR",
            period_key="",  # missing!
            event_type="earnings",
        )
        story_key = compute_story_key("TEST_001", "earnings", "PLTR", "Q1-2026")
        mem = make_event_memory({
            "TEST_001": [{
                "story_key": story_key,
                "fingerprint": "old_fp",
                "title": "PLTR Q1",
                "event_type": "earnings",
                "stage": "reported",
                "first_seen_at": "2026-04-01",
                "last_seen_at": "2026-04-06",
                "status": "new",
            }]
        })
        result = classify_event(ev, mem)
        assert result == "new"

    def test_periodic_event_types_set(self):
        """Verify the periodic event types set contains expected values."""
        assert "earnings" in PERIODIC_EVENT_TYPES
        assert "dividend" in PERIODIC_EVENT_TYPES
        assert "litigation" not in PERIODIC_EVENT_TYPES


# ---------------------------------------------------------------------------
# update_event_memory
# ---------------------------------------------------------------------------
class TestUpdateEventMemory:
    def test_new_event_added(self):
        ev = make_event(story_anchor="PLTR", period_key="Q1-2026")
        mem = make_event_memory()
        cls = {"test_key": "new"}
        update_event_memory(mem, "TEST_001", [ev], cls, included_keys={"test_key"})
        stored = mem["holdings"]["TEST_001"]["events"]
        assert len(stored) == 1
        assert stored[0]["title"] == ev.title

    def test_last_seen_at_updated_for_all_events(self):
        """H4 fix: all events passed to update_event_memory should refresh
        last_seen_at, not just selected ones."""
        story_key = compute_story_key("TEST_001", "earnings", "PLTR", "Q1-2026")
        mem = make_event_memory({
            "TEST_001": [{
                "story_key": story_key,
                "fingerprint": "old_fp",
                "title": "PLTR Q1 Earnings",
                "event_type": "earnings",
                "stage": "reported",
                "first_seen_at": "2026-03-01",
                "last_seen_at": "2026-03-15",
                "status": "new",
                "memo_appearances": 1,
            }]
        })
        # Pass event but NOT in included_keys (simulating a suppressed duplicate)
        ev = make_event(
            story_anchor="PLTR", period_key="Q1-2026", event_type="earnings",
        )
        update_event_memory(mem, "TEST_001", [ev], {}, included_keys=set())
        stored = mem["holdings"]["TEST_001"]["events"][0]
        today = datetime.now().strftime("%Y-%m-%d")
        assert stored["last_seen_at"] == today

    def test_last_included_at_only_for_selected(self):
        """last_included_at should only be set for events in included_keys."""
        ev = make_event(story_anchor="NEW", event_type="operational_update")
        mem = make_event_memory()
        cls_key = ev.title  # no anchor, so title is the key
        # Not included
        update_event_memory(mem, "TEST_001", [ev], {cls_key: "new"}, included_keys=set())
        stored = mem["holdings"]["TEST_001"]["events"][0]
        assert "last_included_at" not in stored or stored.get("last_included_at") is None


# ---------------------------------------------------------------------------
# match_triggers_to_events (M2 fix)
# ---------------------------------------------------------------------------
class TestMatchTriggersToEvents:
    def test_anchor_match(self):
        triggers = [{"description": "Check PLTR Q2 earnings release"}]
        events = [make_event(story_anchor="pltr")]
        matched = match_triggers_to_events(triggers, events)
        assert len(matched) == 1

    def test_title_keyword_match(self):
        triggers = [{"description": "Check litigation ruling"}]
        events = [make_event(title="SEC litigation ruling expected in May")]
        matched = match_triggers_to_events(triggers, events)
        assert len(matched) == 1

    def test_no_match(self):
        triggers = [{"description": "Check XYZ Corp dividend announcement"}]
        events = [make_event(story_anchor="PLTR", title="Palantir Q1 earnings")]
        matched = match_triggers_to_events(triggers, events)
        assert len(matched) == 0

    def test_empty_inputs(self):
        assert match_triggers_to_events([], []) == []
        assert match_triggers_to_events([{"description": "test"}], []) == []
        assert match_triggers_to_events([], [make_event()]) == []
