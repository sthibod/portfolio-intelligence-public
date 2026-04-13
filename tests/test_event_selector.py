"""Tests for event_selector — deterministic inclusion rules."""

import pytest
from conftest import make_event, make_config
from event_selector import select_events, SelectionThresholds
from memory_manager import compute_story_key


DEFAULT_THRESHOLDS = SelectionThresholds()


def _select(events, config=None, classifications=None, thresholds=None):
    config = config or make_config()
    classifications = classifications or {}
    thresholds = thresholds or DEFAULT_THRESHOLDS
    selected, decisions = select_events(events, config, classifications, thresholds)
    return selected, decisions


# ---------------------------------------------------------------------------
# Materiality threshold
# ---------------------------------------------------------------------------
class TestMaterialityThreshold:
    def test_above_threshold_included(self):
        ev = make_event(materiality_score=0.6)
        selected, _ = _select([ev])
        assert len(selected) == 1

    def test_below_threshold_excluded(self):
        ev = make_event(materiality_score=0.3)
        selected, _ = _select([ev])
        assert len(selected) == 0

    def test_at_threshold_included(self):
        ev = make_event(materiality_score=0.4)
        selected, _ = _select([ev])
        assert len(selected) == 1


# ---------------------------------------------------------------------------
# Confidence threshold
# ---------------------------------------------------------------------------
class TestConfidenceThreshold:
    def test_below_confidence_excluded(self):
        ev = make_event(confidence_score=0.2, materiality_score=0.8)
        selected, _ = _select([ev])
        assert len(selected) == 0

    def test_at_confidence_included(self):
        ev = make_event(confidence_score=0.3, materiality_score=0.8)
        selected, _ = _select([ev])
        assert len(selected) == 1


# ---------------------------------------------------------------------------
# Priority event type carve-out (M4 fix)
# ---------------------------------------------------------------------------
class TestPriorityEventTypeCarveout:
    def test_priority_type_below_materiality_above_floor_included(self):
        """Litigation event with materiality 0.3 (below 0.4 threshold) but above
        the priority floor (0.25) should be included."""
        ev = make_event(event_type="litigation", materiality_score=0.3)
        selected, _ = _select([ev])
        assert len(selected) == 1

    def test_priority_type_below_floor_excluded(self):
        """Litigation event with materiality 0.2 (below the 0.25 priority floor)
        should be excluded."""
        ev = make_event(event_type="litigation", materiality_score=0.2)
        selected, _ = _select([ev])
        assert len(selected) == 0

    def test_config_priority_types_also_carvedout(self):
        """Event types in config.priority_event_types get the same carve-out."""
        ev = make_event(event_type="earnings", materiality_score=0.3)
        config = make_config(priority_event_types=["earnings"])
        selected, _ = _select([ev], config=config)
        assert len(selected) == 1

    def test_non_priority_type_below_threshold_excluded(self):
        ev = make_event(event_type="operational_update", materiality_score=0.3)
        selected, _ = _select([ev])
        assert len(selected) == 0


# ---------------------------------------------------------------------------
# Duplicate suppression
# ---------------------------------------------------------------------------
class TestDuplicateSuppression:
    def test_duplicate_suppressed(self):
        ev = make_event(materiality_score=0.8)
        cls = {ev.title: "duplicate"}
        selected, _ = _select([ev], classifications=cls)
        assert len(selected) == 0

    def test_update_passes_through(self):
        ev = make_event(materiality_score=0.8)
        cls = {ev.title: "update"}
        selected, _ = _select([ev], classifications=cls)
        assert len(selected) == 1

    def test_escalation_passes_through(self):
        ev = make_event(materiality_score=0.8)
        cls = {ev.title: "escalation"}
        selected, _ = _select([ev], classifications=cls)
        assert len(selected) == 1

    def test_story_key_used_for_classification_lookup(self):
        """When story_anchor is present, classification key should be the
        story_key hash, not the title."""
        ev = make_event(
            materiality_score=0.8,
            story_anchor="PLTR",
            period_key="Q1-2026",
        )
        story_key = compute_story_key(
            ev.holding_id, ev.event_type, ev.story_anchor, ev.period_key
        )
        # Classify by story_key → duplicate; title → new
        cls = {story_key: "duplicate", ev.title: "new"}
        selected, _ = _select([ev], classifications=cls)
        # Should use story_key, so duplicate → suppressed
        assert len(selected) == 0


# ---------------------------------------------------------------------------
# High-priority people elevation
# ---------------------------------------------------------------------------
class TestHighPriorityPeopleElevation:
    def test_high_priority_person_lowers_threshold(self):
        """Event mentioning a high-priority person should use the lowered
        materiality threshold (0.25 instead of 0.4)."""
        ev = make_event(
            materiality_score=0.3,
            people=["John Smith"],
        )
        config = make_config(
            key_people=[{"name": "John Smith", "priority": "high"}]
        )
        selected, _ = _select([ev], config=config)
        assert len(selected) == 1

    def test_non_priority_person_uses_standard_threshold(self):
        ev = make_event(
            materiality_score=0.3,
            people=["John Smith"],
        )
        config = make_config(
            key_people=[{"name": "John Smith", "priority": "low"}]
        )
        selected, _ = _select([ev], config=config)
        assert len(selected) == 0
