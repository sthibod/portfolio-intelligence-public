"""Tests for event_parser — JSON extraction, repair, and field parsing."""

import json
import pytest
from event_parser import parse_response, StructuredEvent, ParsedResult


SAMPLE_EVENT_JSON = json.dumps([{
    "event_type": "earnings",
    "title": "Q1 2026 Earnings Beat",
    "event_date": "2026-04-10",
    "summary": "Company reported strong Q1 results.",
    "people": ["CEO Jane Smith"],
    "sources": [{"url": "https://example.com", "source_name": "Example", "source_type": "primary"}],
    "materiality_score": 0.8,
    "novelty_score": 0.7,
    "confidence_score": 0.9,
    "reason": "Beat estimates by 15%",
    "status": "new",
    "story_anchor": "TST",
    "period_key": "Q1-2026",
    "stage": "reported",
    "recommended_action": None,
    "watch_triggers": [{"check_date": "2026-07-15", "description": "Q2 earnings", "condition": "Beat or miss"}],
}])


def _make_response(json_str: str, markdown: str = "## Analysis\nSome markdown.") -> str:
    return f"```json\n{json_str}\n```\n\n{markdown}"


# ---------------------------------------------------------------------------
# Valid JSON extraction
# ---------------------------------------------------------------------------
class TestValidJsonExtraction:
    def test_single_event_parsed(self):
        raw = _make_response(SAMPLE_EVENT_JSON)
        result = parse_response(raw, "TEST_001")
        assert len(result.events) == 1
        assert result.events[0].event_type == "earnings"
        assert result.events[0].title == "Q1 2026 Earnings Beat"
        assert result.events[0].holding_id == "TEST_001"
        assert not result.needs_retry

    def test_markdown_extracted(self):
        raw = _make_response(SAMPLE_EVENT_JSON, "## My Analysis\nDetails here.")
        result = parse_response(raw, "TEST_001")
        assert "My Analysis" in result.markdown

    def test_empty_array(self):
        raw = _make_response("[]")
        result = parse_response(raw, "TEST_001")
        assert len(result.events) == 0
        assert not result.needs_retry

    def test_multiple_events(self):
        events = json.dumps([
            {"event_type": "earnings", "title": "Event 1", "materiality_score": 0.7},
            {"event_type": "litigation", "title": "Event 2", "materiality_score": 0.9},
        ])
        raw = _make_response(events)
        result = parse_response(raw, "TEST_001")
        assert len(result.events) == 2


# ---------------------------------------------------------------------------
# Missing JSON → needs_retry (A1 fix)
# ---------------------------------------------------------------------------
class TestMissingJson:
    def test_no_json_block_sets_needs_retry(self):
        raw = "## Analysis\nHere is some markdown with no JSON block."
        result = parse_response(raw, "TEST_001")
        assert result.needs_retry is True
        assert len(result.events) == 0
        assert result.markdown == raw

    def test_malformed_json_sets_needs_retry(self):
        raw = "```json\n{not valid json at all\n```\n\nSome markdown."
        result = parse_response(raw, "TEST_001")
        assert result.needs_retry is True
        assert len(result.events) == 0


# ---------------------------------------------------------------------------
# NO MATERIAL DEVELOPMENTS detection
# ---------------------------------------------------------------------------
class TestNoMaterial:
    def test_no_material_flag(self):
        raw = "NO MATERIAL DEVELOPMENTS identified in the lookback period."
        result = parse_response(raw, "TEST_001")
        assert result.no_material is True

    def test_case_insensitive_detection(self):
        raw = "no material developments were found."
        result = parse_response(raw, "TEST_001")
        assert result.no_material is True


# ---------------------------------------------------------------------------
# Field defaults and clamping
# ---------------------------------------------------------------------------
class TestFieldDefaults:
    def test_missing_fields_get_defaults(self):
        events = json.dumps([{"title": "Minimal event"}])
        raw = _make_response(events)
        result = parse_response(raw, "TEST_001")
        assert len(result.events) == 1
        ev = result.events[0]
        assert ev.event_type == "operational_update"
        assert ev.materiality_score == 0.5
        assert ev.confidence_score == 0.5
        assert ev.holding_id == "TEST_001"
        assert ev.status == "new"

    def test_scores_clamped_to_0_1(self):
        events = json.dumps([{
            "title": "Extreme scores",
            "materiality_score": 1.5,
            "confidence_score": -0.3,
            "novelty_score": 2.0,
        }])
        raw = _make_response(events)
        result = parse_response(raw, "TEST_001")
        ev = result.events[0]
        assert ev.materiality_score == 1.0
        assert ev.confidence_score == 0.0
        assert ev.novelty_score == 1.0

    def test_title_truncated_to_120_chars(self):
        long_title = "A" * 200
        events = json.dumps([{"title": long_title}])
        raw = _make_response(events)
        result = parse_response(raw, "TEST_001")
        assert len(result.events[0].title) == 120


# ---------------------------------------------------------------------------
# StructuredEvent serialization round-trip
# ---------------------------------------------------------------------------
class TestEventSerialization:
    def test_to_dict_from_dict_roundtrip(self):
        events = json.dumps([{
            "event_type": "litigation",
            "title": "SEC v Acme",
            "event_date": "2026-04-01",
            "summary": "Case filed",
            "people": ["John Doe"],
            "sources": [{"url": "https://sec.gov", "source_name": "SEC", "source_type": "regulatory"}],
            "materiality_score": 0.9,
            "novelty_score": 0.8,
            "confidence_score": 0.95,
            "reason": "New filing",
            "status": "new",
            "story_anchor": "sec-v-acme-24-cv-1234",
            "period_key": "",
            "stage": "filed",
            "recommended_action": "Monitor case docket",
            "watch_triggers": [{"check_date": "2026-06-01", "description": "Hearing", "condition": "Ruling"}],
        }])
        raw = _make_response(events)
        result = parse_response(raw, "TEST_001")
        ev = result.events[0]

        d = ev.to_dict()
        ev2 = StructuredEvent.from_dict(d)
        assert ev2.title == ev.title
        assert ev2.story_anchor == ev.story_anchor
        assert ev2.materiality_score == ev.materiality_score
        assert len(ev2.sources) == 1
        assert len(ev2.watch_triggers) == 1
        assert ev2.watch_triggers[0].check_date == "2026-06-01"
