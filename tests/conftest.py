"""Shared fixtures for pipeline unit tests."""

import pytest
from dataclasses import field

from event_parser import StructuredEvent, Source, WatchTrigger
from config_loader import HoldingConfig


# ---------------------------------------------------------------------------
# Factory helpers
# ---------------------------------------------------------------------------
def make_event(
    holding_id: str = "TEST_001",
    event_type: str = "operational_update",
    title: str = "Test event title",
    materiality_score: float = 0.7,
    confidence_score: float = 0.8,
    novelty_score: float = 0.7,
    story_anchor: str = "",
    period_key: str = "",
    stage: str = "",
    status: str = "new",
    people: list[str] | None = None,
    event_date: str | None = "2026-04-10",
    sources: list[Source] | None = None,
    watch_triggers: list[WatchTrigger] | None = None,
    recommended_action: str | None = None,
) -> StructuredEvent:
    return StructuredEvent(
        holding_id=holding_id,
        event_type=event_type,
        title=title,
        event_date=event_date,
        summary=f"Summary of {title}",
        people=people or [],
        sources=sources or [],
        materiality_score=materiality_score,
        novelty_score=novelty_score,
        confidence_score=confidence_score,
        reason="Test reason",
        status=status,
        story_anchor=story_anchor,
        period_key=period_key,
        stage=stage,
        recommended_action=recommended_action,
        watch_triggers=watch_triggers or [],
    )


def make_config(
    holding_id: str = "TEST_001",
    holding_name: str = "Test Corp",
    asset_type: str = "public_equity",
    priority_tier: str = "medium",
    ticker: str = "TST",
    priority_event_types: list[str] | None = None,
    key_people: list[dict] | None = None,
) -> HoldingConfig:
    return HoldingConfig(
        holding_id=holding_id,
        holding_name=holding_name,
        display_name=holding_name,
        asset_type=asset_type,
        subtype="",
        status="active",
        priority_tier=priority_tier,
        ticker=ticker,
        ticker_display=ticker or "Private",
        aliases=[],
        description_one_line="A test holding",
        thesis_summary="Test thesis",
        why_we_own_it="Test rationale",
        key_debate="Test debate",
        risk_tags=[],
        thesis_keywords=[],
        priority_event_types=priority_event_types or [],
        secondary_event_types=[],
        recency_days=14,
        memory_days=30,
        key_people=key_people or [],
    )


def make_event_memory(holdings: dict | None = None) -> dict:
    """Build a minimal event_memory dict.

    holdings: {holding_id: [{"story_key", "fingerprint", "title", ...}, ...]}
    """
    mem = {"last_run": "2026-04-06", "holdings": {}}
    for hid, events in (holdings or {}).items():
        mem["holdings"][hid] = {"events": events}
    return mem


# ---------------------------------------------------------------------------
# Pytest fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def sample_event():
    return make_event()


@pytest.fixture
def sample_config():
    return make_config()


@pytest.fixture
def empty_memory():
    return make_event_memory()
