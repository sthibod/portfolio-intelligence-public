"""
Event parser — extracts structured JSON events and markdown from raw Claude
responses.

The response format is: a fenced ```json block with structured events,
followed by the standard markdown briefing. The parser gracefully handles
malformed JSON by falling back to markdown-only output.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------
@dataclass
class Source:
    """A source reference for a structured event."""

    url: str
    source_name: str
    source_type: str  # primary, regulatory, major_financial_press, etc.


@dataclass
class WatchTrigger:
    """A time-gated monitoring item to check in a future run."""

    check_date: str  # YYYY-MM-DD
    description: str
    condition: str  # what outcome would be material


@dataclass
class StructuredEvent:
    """A single structured event extracted from a holding's research response."""

    holding_id: str
    event_type: str
    title: str
    event_date: str | None
    summary: str
    people: list[str]
    sources: list[Source]
    materiality_score: float
    novelty_score: float
    confidence_score: float
    reason: str
    status: str  # "new", "ongoing", "escalated"
    story_anchor: str = ""  # stable identifier (ticker, person name, case number)
    period_key: str = ""  # temporal bucket (Q1-2026, 2026-04, etc.)
    stage: str = ""  # lifecycle stage (reported, announced, effective, etc.)
    recommended_action: str | None = None
    watch_triggers: list[WatchTrigger] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> "StructuredEvent":
        """Deserialize from a JSON-compatible dict."""
        sources = []
        for s in d.get("sources", []):
            if isinstance(s, dict):
                sources.append(
                    Source(
                        url=s.get("url", ""),
                        source_name=s.get("source_name", ""),
                        source_type=s.get("source_type", "low_confidence"),
                    )
                )
        triggers = []
        for t in d.get("watch_triggers", []):
            if isinstance(t, dict):
                triggers.append(
                    WatchTrigger(
                        check_date=t.get("check_date", ""),
                        description=t.get("description", ""),
                        condition=t.get("condition", ""),
                    )
                )
        return cls(
            holding_id=d.get("holding_id", ""),
            event_type=d.get("event_type", ""),
            title=d.get("title", ""),
            event_date=d.get("event_date"),
            summary=d.get("summary", ""),
            people=d.get("people", []),
            sources=sources,
            materiality_score=float(d.get("materiality_score", 0)),
            novelty_score=float(d.get("novelty_score", 0)),
            confidence_score=float(d.get("confidence_score", 0)),
            reason=d.get("reason", ""),
            status=d.get("status", "new"),
            story_anchor=d.get("story_anchor", ""),
            period_key=d.get("period_key", ""),
            stage=d.get("stage", ""),
            recommended_action=d.get("recommended_action"),
            watch_triggers=triggers,
        )

    def to_dict(self) -> dict:
        """Serialize to a JSON-compatible dict."""
        return {
            "holding_id": self.holding_id,
            "event_type": self.event_type,
            "title": self.title,
            "event_date": self.event_date,
            "summary": self.summary,
            "people": self.people,
            "sources": [
                {
                    "url": s.url,
                    "source_name": s.source_name,
                    "source_type": s.source_type,
                }
                for s in self.sources
            ],
            "materiality_score": self.materiality_score,
            "novelty_score": self.novelty_score,
            "confidence_score": self.confidence_score,
            "reason": self.reason,
            "status": self.status,
            "story_anchor": self.story_anchor,
            "period_key": self.period_key,
            "stage": self.stage,
            "recommended_action": self.recommended_action,
            "watch_triggers": [
                {
                    "check_date": t.check_date,
                    "description": t.description,
                    "condition": t.condition,
                }
                for t in self.watch_triggers
            ],
        }


@dataclass
class ParsedResult:
    """Result of parsing a raw Claude response."""

    events: list[StructuredEvent] = field(default_factory=list)
    markdown: str = ""
    parse_errors: list[str] = field(default_factory=list)
    no_material: bool = False
    needs_retry: bool = False  # True when JSON was missing or unrepairable


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
def _extract_json_block(text: str) -> tuple[str | None, str]:
    """
    Extract the first fenced ```json ... ``` block from text.
    Returns (json_string, remaining_text). If no block found, returns (None, text).
    Handles unclosed fences by treating everything after ```json as JSON.
    """
    pattern = r"```json\s*\n(.*?)```"
    match = re.search(pattern, text, re.DOTALL)
    if match:
        json_str = match.group(1).strip()
        remaining = text[: match.start()] + text[match.end() :]
        return json_str, remaining.strip()

    # Fallback: unclosed ```json fence — find the JSON array end manually
    open_match = re.search(r"```json\s*\n", text)
    if open_match:
        json_start = open_match.end()
        raw_json = text[json_start:]
        # Find the end of the JSON array by bracket matching
        bracket_depth = 0
        json_end = None
        for i, ch in enumerate(raw_json):
            if ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth -= 1
                if bracket_depth == 0:
                    json_end = i + 1
                    break
        if json_end is not None:
            json_str = raw_json[:json_end].strip()
            # Remaining text is everything before the fence + everything after the JSON
            remaining = text[: open_match.start()] + raw_json[json_end:]
            # Clean up any trailing ``` or whitespace
            remaining = re.sub(r"^\s*```\s*", "", remaining).strip()
            return json_str, remaining
        else:
            # Can't find array end — treat entire remainder as JSON
            log.warning("Unclosed JSON fence with no matching brackets — attempting full extraction")
            return raw_json.strip(), text[: open_match.start()].strip()

    return None, text


def _parse_event_dict(raw: dict, holding_id: str) -> StructuredEvent:
    """Parse a single event dict into a StructuredEvent."""
    sources = []
    for s in raw.get("sources", []):
        if isinstance(s, dict):
            sources.append(
                Source(
                    url=s.get("url", ""),
                    source_name=s.get("source_name", ""),
                    source_type=s.get("source_type", "low_confidence"),
                )
            )

    triggers = []
    for t in raw.get("watch_triggers", []):
        if isinstance(t, dict):
            triggers.append(
                WatchTrigger(
                    check_date=t.get("check_date", ""),
                    description=t.get("description", ""),
                    condition=t.get("condition", ""),
                )
            )

    title = raw.get("title", "Untitled event")[:120]
    raw_date = raw.get("event_date")
    validated_date, date_warning = _validate_event_date(raw_date, holding_id, title)
    if date_warning:
        log.warning(date_warning)

    return StructuredEvent(
        holding_id=holding_id,
        event_type=raw.get("event_type", "operational_update"),
        title=title,
        event_date=validated_date,
        summary=raw.get("summary", ""),
        people=raw.get("people", []),
        sources=sources,
        materiality_score=_clamp(raw.get("materiality_score", 0.5)),
        novelty_score=_clamp(raw.get("novelty_score", 0.5)),
        confidence_score=_clamp(raw.get("confidence_score", 0.5)),
        reason=raw.get("reason", ""),
        status=raw.get("status", "new"),
        story_anchor=raw.get("story_anchor", ""),
        period_key=raw.get("period_key", ""),
        stage=raw.get("stage", ""),
        recommended_action=raw.get("recommended_action"),
        watch_triggers=triggers,
    )


def _validate_event_date(
    date_str: str | None, holding_id: str, title: str
) -> tuple[str | None, str | None]:
    """
    Validate an event_date string for plausibility.

    Returns (validated_date, warning_or_None).
    - Nullifies dates more than 7 days in the future (likely hallucinated).
    - Warns on dates more than 2 years old (possible year confusion).
    - Returns the date as-is if it passes validation.
    """
    if not date_str:
        return None, None

    try:
        event_dt = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None, (
            f"[{holding_id}] Invalid date format '{date_str}' on "
            f"'{title}' — nullified"
        )

    now = datetime.now()

    # Future dates beyond 7 days are almost certainly hallucinated
    if event_dt > now + timedelta(days=7):
        return None, (
            f"[{holding_id}] Future date {date_str} on '{title}' "
            f"is >7 days ahead — nullified (likely hallucinated)"
        )

    # Dates more than 2 years old may indicate year confusion
    # (e.g., reporting a 2025 event as 2026). Keep the date but warn.
    if event_dt < now - timedelta(days=730):
        return date_str, (
            f"[{holding_id}] Old date {date_str} on '{title}' "
            f"is >2 years ago — verify accuracy"
        )

    return date_str, None


def _clamp(value, low=0.0, high=1.0) -> float:
    """Clamp a numeric value to [low, high]."""
    try:
        v = float(value)
        return max(low, min(high, v))
    except (TypeError, ValueError):
        return 0.5


def _repair_truncated_json(json_str: str) -> list[dict] | None:
    """
    Attempt to recover complete event objects from truncated JSON.

    When the model hits max_tokens mid-JSON, the array is cut off like:
        [{...}, {...}, {"title": "Some trun
    We find the last complete object boundary and parse everything before it.
    Returns a list of dicts on success, or None if recovery fails.
    """
    # Walk backwards from the end to find the last '},' or '}' that closes
    # a top-level array element. We look for the pattern: a closing brace
    # followed by a comma (or end of complete object) at bracket depth 1.
    # Simpler approach: repeatedly trim from the end and try to parse.
    # Start by stripping any trailing incomplete characters.

    # Find all positions where a top-level object closes: '},\n' at depth 1
    bracket_depth = 0
    last_complete_obj_end = None
    in_string = False
    escape_next = False

    for i, ch in enumerate(json_str):
        if escape_next:
            escape_next = False
            continue
        if ch == "\\":
            escape_next = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue

        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
        elif ch == "{":
            bracket_depth += 1
        elif ch == "}":
            bracket_depth -= 1
            # A closing brace at depth 1 means we just closed a top-level
            # array element (depth: 0=outside, 1=in array, 2+=in object)
            if bracket_depth == 1:
                last_complete_obj_end = i

    if last_complete_obj_end is None:
        return None

    # Slice up to and including the last complete object, then close the array
    repaired = json_str[: last_complete_obj_end + 1].rstrip().rstrip(",") + "\n]"
    # Ensure it starts with [
    if not repaired.lstrip().startswith("["):
        repaired = "[\n" + repaired

    try:
        parsed = json.loads(repaired)
        if isinstance(parsed, list) and len(parsed) > 0:
            return parsed
    except json.JSONDecodeError:
        pass

    return None


def clean_markdown(text: str) -> str:
    """
    Post-process markdown output to fix common agent output artifacts:
    1. Strip preamble text (agent thinking) before the first heading
    2. Collapse stray line breaks and leading whitespace within numbered items
    3. Remove absence-of-news boilerplate ("No material public activity", etc.)
    """
    if not text:
        return text

    # --- 1. Strip preamble before the first heading or HR ---
    # Agent sometimes emits reasoning text before the structured markdown.
    # Find the first markdown heading (## or ###) or HR (---) and discard everything before it.
    first_heading = re.search(r"^(#{1,3}\s|---)", text, re.MULTILINE)
    if first_heading:
        text = text[first_heading.start():]

    # --- 2. Collapse stray whitespace within numbered items ---
    # Matches "1.", "1. foo", "**1.** foo" at line start. The trailing `\s`
    # is made optional so a lone "1." on its own line (with content below it)
    # still triggers the accumulator.
    numbered_re = re.compile(r"^(?:\*\*)?\d+\.(?:\s|$)")
    bold_label_re = re.compile(r"^\*\*[^*]+\*\*$")

    lines = text.split("\n")
    cleaned = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()  # Strip trailing whitespace (kills soft breaks)

        # Detect a numbered item
        if numbered_re.match(line):
            parts = [line]
            i += 1
            while i < len(lines):
                next_line = lines[i].rstrip()
                stripped = next_line.strip()

                # Stop conditions: new structure element
                if numbered_re.match(stripped):
                    break
                if stripped.startswith(("## ", "### ", "---", "# ")):
                    break
                if stripped.startswith(("- ", "* ")):
                    break
                if bold_label_re.match(stripped):
                    # A standalone bold label (e.g. **Jane Doe**) marks the
                    # start of a sibling entry and must not be merged into
                    # the preceding numbered item.
                    break

                # Skip blank lines within a numbered item
                if not stripped:
                    i += 1
                    continue

                # Continuation text: append with a space
                parts.append(stripped)
                i += 1

            cleaned.append(" ".join(parts))
            continue

        cleaned.append(line)
        i += 1

    text = "\n".join(cleaned)

    # --- 2b. Collapse soft line breaks within ordinary paragraphs ---
    # Without this, the downstream renderer wraps each line in its own <p>
    # and multi-line constructs (e.g., parentheticals broken across lines by
    # the model) show up as three disjoint paragraphs in the PDF.
    def _is_structural(raw_line: str) -> bool:
        s = raw_line.lstrip()
        if not s:
            return False
        if s.startswith("#"):
            return True
        if s.startswith("---"):
            return True
        if s.startswith("- ") or s.startswith("* "):
            return True
        if numbered_re.match(s):
            return True
        # Standalone bold label like **Jane Doe**
        if bold_label_re.match(s):
            return True
        return False

    rewrapped: list[str] = []
    pending: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            if pending:
                rewrapped.append(" ".join(pending))
                pending = []
            rewrapped.append("")
            continue
        if _is_structural(line):
            if pending:
                rewrapped.append(" ".join(pending))
                pending = []
            rewrapped.append(line)
            continue
        pending.append(stripped)
    if pending:
        rewrapped.append(" ".join(pending))

    text = "\n".join(rewrapped)

    # --- 3. Remove absence-of-news boilerplate ---
    # Patterns that report the absence of events rather than actual developments.
    # Each pattern must end with a period and be followed by end-of-line or
    # end-of-string; otherwise we would strip the prefix of a real sentence
    # like "No material public activity was identified for X" and leave
    # dangling fragments glued onto headings.
    absence_cores = [
        # "No departure or negative signals observed."
        r"No departure (?:or negative )?signals? observed",
        # "No material public activity."  -- only as a full bare phrase
        r"No material public activity",
        # "No departure risk or adverse commentary identified ..."
        r"No departure risk (?:or adverse commentary )?identified[^.\n]*",
        # "No recent departure signals."
        r"No recent departure signals?",
        # "No departure signals, compensation changes, or insider transactions noted..."
        r"No departure signals?,? (?:compensation changes,? )?(?:or )?insider transactions? noted[^.\n]*",
        # "No material changes" / "No changes observed"
        r"No (?:material )?changes? (?:observed|noted|identified|detected)",
    ]
    for core in absence_cores:
        # Whole-line match: the absence core may be surrounded only by
        # optional whitespace and must end with a period at end-of-line.
        text = re.sub(
            rf"(?m)^[ \t]*{core}\.[ \t]*$\n?",
            "",
            text,
        )

    # Remove key person entries that are now empty after stripping absence text
    # Pattern: **Name, Title:**\n\n (followed by another ** or ### or ---)
    text = re.sub(
        r"\*\*[^*]+\*\*\s*\n\s*\n(?=\s*(?:\*\*|###|---|$))",
        "",
        text,
    )

    # --- 4. Strip lookback window / briefing date references ---
    # "Intelligence Briefing — 45-Day Window (through April 8, 2026)"
    text = re.sub(r"\*?\*?Intelligence Briefing[^\n]*\n*", "", text)
    # "Briefing Period: ... | Briefing Date: ..."
    text = re.sub(r"\*?\*?Briefing (?:Period|Date)[^\n]*\n*", "", text)
    # "Period: Feb 23 – Apr 8, 2026 (45-day lookback)" as a standalone line
    text = re.sub(r"\*[^*]*\d+-day lookback[^*]*\*\s*\n*", "", text)
    # Italic disclaimer lines referencing the lookback window
    text = re.sub(r"\*[^*]*(?:lookback window|fall within the)[^*]*\*\s*\n*", "", text)
    # Inline references like "within the 45-day window" or "during the lookback period"
    text = re.sub(r"\s*\(?\bwithin the \d+-day (?:window|lookback)\b\)?\s*", " ", text)
    text = re.sub(r"\s*\bduring the (?:lookback|coverage) period\b\s*", " ", text)
    # Clean up double spaces and space-before-period left by stripping
    text = re.sub(r" {2,}", " ", text)
    text = re.sub(r" \.", ".", text)

    # --- 5. Strip per-holding Watch Triggers section (consolidated elsewhere) ---
    text = re.sub(
        r"### Watch Triggers\n.*?(?=\n###|\n---|\Z)",
        "",
        text,
        flags=re.DOTALL,
    )

    # --- 6. Flag future-dated references in prose ---
    # Catch hallucinated dates where the LLM places a past event in the
    # current or future year (e.g., "Liberation Day in April 2026" when
    # the event actually occurred in April 2025).
    now = datetime.now()
    future_cutoff_year = now.year
    future_cutoff_month = now.month + 1  # allow referencing ~1 month ahead
    if future_cutoff_month > 12:
        future_cutoff_year += 1
        future_cutoff_month -= 12

    # Match patterns like "in April 2027", "on March 15, 2027", "April 2027"
    # where the date is clearly in the future beyond the near-term window.
    _month_names = (
        "January|February|March|April|May|June|July|August|"
        "September|October|November|December"
    )
    future_date_pattern = re.compile(
        rf"(?:in |on |of )?({_month_names})\s+(?:\d{{1,2}},?\s+)?(\d{{4}})",
        re.IGNORECASE,
    )
    for match in future_date_pattern.finditer(text):
        month_str = match.group(1)
        year = int(match.group(2))
        month_num = {
            "january": 1, "february": 2, "march": 3, "april": 4,
            "may": 5, "june": 6, "july": 7, "august": 8,
            "september": 9, "october": 10, "november": 11, "december": 12,
        }.get(month_str.lower(), 0)
        if year > future_cutoff_year or (
            year == future_cutoff_year and month_num > future_cutoff_month
        ):
            log.warning(
                "Possible hallucinated future date in markdown: '%s'",
                match.group(0),
            )

    # Collapse runs of 3+ blank lines into 2
    text = re.sub(r"\n{3,}", "\n\n", text)

    return text.strip()


def parse_response(raw_text: str, holding_id: str) -> ParsedResult:
    """
    Parse a raw Claude response into structured events and markdown.

    Expects the response to contain a ```json block with an array of events,
    followed by markdown. Gracefully handles missing or malformed JSON.
    """
    result = ParsedResult()

    if not raw_text:
        result.no_material = True
        return result

    if "NO MATERIAL DEVELOPMENTS" in raw_text.upper():
        result.no_material = True
        # Still try to extract any JSON that might be present (e.g., empty array)
        json_str, markdown = _extract_json_block(raw_text)
        result.markdown = markdown
        return result

    # Extract JSON block
    json_str, markdown = _extract_json_block(raw_text)
    result.markdown = markdown

    if json_str is None:
        result.parse_errors.append(
            f"[{holding_id}] No ```json block found in response. "
            f"Using markdown-only output."
        )
        result.needs_retry = True
        # Use the full text as markdown
        result.markdown = raw_text
        return result

    # Parse JSON
    try:
        events_raw = json.loads(json_str)
    except json.JSONDecodeError as e:
        # Attempt to salvage complete events from truncated JSON
        repaired = _repair_truncated_json(json_str)
        if repaired is not None:
            events_raw = repaired
            result.parse_errors.append(
                f"[{holding_id}] Truncated JSON repaired: recovered "
                f"{len(repaired)} complete event(s) from malformed response."
            )
        else:
            result.parse_errors.append(
                f"[{holding_id}] Malformed JSON in response: {e}. "
                f"Using markdown-only output."
            )
            result.needs_retry = True
            return result

    if not isinstance(events_raw, list):
        result.parse_errors.append(
            f"[{holding_id}] JSON block is not an array. Got {type(events_raw).__name__}. "
            f"Using markdown-only output."
        )
        result.needs_retry = True
        return result

    # Parse individual events
    for i, raw_event in enumerate(events_raw):
        if not isinstance(raw_event, dict):
            result.parse_errors.append(
                f"[{holding_id}] Event {i} is not a dict, skipping."
            )
            continue
        try:
            event = _parse_event_dict(raw_event, holding_id)
            result.events.append(event)
        except Exception as e:
            result.parse_errors.append(
                f"[{holding_id}] Failed to parse event {i}: {e}"
            )

    if result.parse_errors:
        for err in result.parse_errors:
            log.warning(err)

    # Post-process markdown to strip agent artifacts
    result.markdown = clean_markdown(result.markdown)

    log.debug(
        "Parsed %d events for %s (%d parse errors)",
        len(result.events),
        holding_id,
        len(result.parse_errors),
    )

    return result
