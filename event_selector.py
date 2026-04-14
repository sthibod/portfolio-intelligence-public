"""
Event selector — deterministic inclusion rules for filtering structured events
before memo rendering.

Applies materiality, confidence, and dedup thresholds. Elevates events tied
to high-priority key people or priority event types.
"""

import logging
from dataclasses import dataclass, field

from config_loader import HoldingConfig
from event_parser import StructuredEvent
from memory_manager import compute_story_key

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------
@dataclass
class SelectionThresholds:
    """Configurable thresholds for event inclusion."""

    min_materiality: float = 0.4
    min_confidence: float = 0.3
    suppress_duplicates: bool = True
    allow_updates: bool = True
    allow_escalations: bool = True
    always_include_event_types: list[str] = field(
        default_factory=lambda: [
            "litigation",
            "regulatory_action",
            "executive_change",
        ]
    )
    elevate_high_priority_people: bool = True
    elevated_materiality_threshold: float = 0.25  # lower bar for high-priority people
    min_materiality_for_priority: float = 0.25  # floor for always-include event types


DEFAULT_THRESHOLDS = SelectionThresholds()


# ---------------------------------------------------------------------------
# Selection logic
# ---------------------------------------------------------------------------
@dataclass
class SelectionDecision:
    """Record of why an event was included or excluded."""

    event_title: str
    included: bool
    reason: str


def select_events(
    events: list[StructuredEvent],
    config: HoldingConfig,
    classifications: dict[str, str],
    thresholds: SelectionThresholds | None = None,
) -> tuple[list[StructuredEvent], list[SelectionDecision]]:
    """
    Apply deterministic inclusion rules to candidate events.

    Args:
        events: Parsed structured events for one holding
        config: The holding's config (for priority event types, key people)
        classifications: {event_title: "new"|"duplicate"|"update"|"escalation"}
        thresholds: Override default thresholds

    Returns:
        (selected_events, decisions_log)
    """
    if thresholds is None:
        thresholds = DEFAULT_THRESHOLDS

    # Build set of high-priority person names for elevation
    high_priority_people = set()
    if thresholds.elevate_high_priority_people:
        for person in config.key_people:
            if person.get("priority") == "high":
                high_priority_people.add(person.get("name", "").lower())

    selected = []
    decisions = []

    for event in events:
        # Look up classification by story_key first, then title for legacy compat
        cls_key = event.title
        if event.story_anchor:
            cls_key = compute_story_key(
                event.holding_id, event.event_type,
                event.story_anchor, event.period_key,
            )
        classification = classifications.get(cls_key, "new")

        # Rule 0: Penalize undated events from social/low-confidence sources.
        # An event with no date and only social_media or low_confidence sources
        # is likely stale content surfaced by search without recency evidence.
        if event.event_date is None:
            source_types = {s.source_type for s in event.sources}
            weak_sources = {"social_media", "low_confidence", "company_blog"}
            if source_types and source_types.issubset(weak_sources):
                penalized_confidence = event.confidence_score * 0.5
                if penalized_confidence < thresholds.min_confidence:
                    decisions.append(
                        SelectionDecision(
                            event_title=event.title,
                            included=False,
                            reason=(
                                f"Undated event from weak sources "
                                f"({', '.join(sorted(source_types))}); "
                                f"confidence penalized "
                                f"{event.confidence_score:.2f} -> "
                                f"{penalized_confidence:.2f}, "
                                f"below threshold {thresholds.min_confidence}"
                            ),
                        )
                    )
                    log.info(
                        "[%s] Suppressed undated weak-source event: %s",
                        event.holding_id,
                        event.title,
                    )
                    continue
                # If still above threshold after penalty, apply it and continue
                event.confidence_score = penalized_confidence

        # Rule 1: Suppress duplicates
        if classification == "duplicate" and thresholds.suppress_duplicates:
            decisions.append(
                SelectionDecision(
                    event_title=event.title,
                    included=False,
                    reason=f"Duplicate event (fingerprint match, no status change)",
                )
            )
            continue

        # Rule 1b: Allow updates and escalations
        if classification == "update" and not thresholds.allow_updates:
            decisions.append(
                SelectionDecision(
                    event_title=event.title,
                    included=False,
                    reason="Update suppressed by threshold config",
                )
            )
            continue

        if classification == "escalation" and thresholds.allow_escalations:
            # Always include escalations
            selected.append(event)
            decisions.append(
                SelectionDecision(
                    event_title=event.title,
                    included=True,
                    reason=f"Escalation — always included",
                )
            )
            continue

        # Rule 2: Suppress below confidence threshold
        if event.confidence_score < thresholds.min_confidence:
            decisions.append(
                SelectionDecision(
                    event_title=event.title,
                    included=False,
                    reason=(
                        f"Below confidence threshold "
                        f"({event.confidence_score:.2f} < {thresholds.min_confidence})"
                    ),
                )
            )
            continue

        # Rule 3: Check materiality (with exceptions)
        is_always_include_type = (
            event.event_type in thresholds.always_include_event_types
            or event.event_type in config.priority_event_types
        )

        # Rule 4: Elevate events mentioning high-priority people
        involves_high_priority = any(
            p.lower() in high_priority_people for p in event.people
        )
        effective_materiality_threshold = (
            thresholds.elevated_materiality_threshold
            if involves_high_priority
            else thresholds.min_materiality
        )

        if event.materiality_score < effective_materiality_threshold:
            if is_always_include_type and event.materiality_score >= thresholds.min_materiality_for_priority:
                # Still include high-priority event types above confidence floor
                selected.append(event)
                decisions.append(
                    SelectionDecision(
                        event_title=event.title,
                        included=True,
                        reason=(
                            f"Below materiality ({event.materiality_score:.2f}) "
                            f"but priority event type '{event.event_type}'"
                        ),
                    )
                )
                continue

            decisions.append(
                SelectionDecision(
                    event_title=event.title,
                    included=False,
                    reason=(
                        f"Below materiality threshold "
                        f"({event.materiality_score:.2f} < {effective_materiality_threshold})"
                    ),
                )
            )
            continue

        # Passed all filters
        reason_parts = [f"Passed (materiality={event.materiality_score:.2f}, confidence={event.confidence_score:.2f})"]
        if involves_high_priority:
            reason_parts.append("elevated for high-priority person")
        if is_always_include_type:
            reason_parts.append(f"priority event type '{event.event_type}'")
        if classification == "update":
            reason_parts.append("updated from prior report")

        selected.append(event)
        decisions.append(
            SelectionDecision(
                event_title=event.title,
                included=True,
                reason="; ".join(reason_parts),
            )
        )

    log.info(
        "[%s] Event selection: %d/%d events selected",
        config.holding_id,
        len(selected),
        len(events),
    )

    return selected, decisions
