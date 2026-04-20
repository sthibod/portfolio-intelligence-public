"""Regression guards for memo rendering issues seen in the April 18 team memo.

Covers three specific bugs:

1. Absence-pattern scrubber was eating the prefix of real sentences and
   gluing the rest onto section headings ("### Key Person Updates was
   identified for X...").
2. A lone "1." on its own line with content below it was not being
   joined, producing an orphan list marker in the PDF.
3. Consolidated Action Items were being hard-truncated with "...".
   The renderer now extracts the LLM's own bolded TL;DR header instead.

Also asserts the PDF cover page fields are pulled from the top of the
markdown correctly.
"""

from __future__ import annotations

from event_parser import clean_markdown
from memo_renderer import _truncate_action_item, extract_action_items_raw
from delivery import _extract_cover_fields


# ---------------------------------------------------------------------------
# Absence-pattern precision
# ---------------------------------------------------------------------------
class TestAbsencePatternPrecision:
    def test_real_sentence_is_preserved(self):
        """'No material public activity was identified for X' is a real
        analyst sentence, not boilerplate. It must survive clean_markdown."""
        md = (
            "### Key Person Updates\n\n"
            "No material public activity was identified for Strauss Zelnick, "
            "Karl Slatoff, or Lainie Goldstein during the coverage window.\n"
        )
        out = clean_markdown(md)
        assert "### Key Person Updates" in out
        assert "No material public activity was identified for Strauss" in out
        # Section heading is preserved intact, not glued to the paragraph
        assert "### Key Person Updates was identified" not in out

    def test_standalone_absence_phrase_is_stripped(self):
        """A bare 'No material public activity.' on its own line is
        boilerplate and should be removed."""
        md = (
            "### Key Person Updates\n\n"
            "**John Smith**\n"
            "No material public activity.\n\n"
            "**Jane Doe**\n"
        )
        out = clean_markdown(md)
        assert "No material public activity." not in out

    def test_heading_intact_when_absence_phrase_is_a_real_sentence(self):
        md = (
            "### Key Person Updates\n\n"
            "No departure signals observed at the senior level during the "
            "coverage window, though we noted an insider purchase.\n"
        )
        out = clean_markdown(md)
        assert "### Key Person Updates" in out
        # The full sentence stayed intact
        assert "No departure signals observed at the senior level" in out


# ---------------------------------------------------------------------------
# Numbered-item continuation
# ---------------------------------------------------------------------------
class TestNumberedItemContinuation:
    def test_bare_marker_with_content_on_next_line(self):
        """The LLM sometimes puts '1.' alone on a line and the item text on
        the next. clean_markdown should merge them into one item."""
        md = (
            "**Jane Doe**\n"
            "1. \n"
            "Doe took on a new board role at ExampleCo in 2025.\n"
            " It is the region's dominant manufacturer.\n"
        )
        out = clean_markdown(md)
        assert "1. Doe took on a new board role" in out
        # The continuation sentence is joined into the same line
        assert "dominant manufacturer." in out
        # No orphan lone "1." in the output
        assert "\n1.\n" not in out
        assert "\n1. \n" not in out

    def test_bold_label_breaks_numbered_accumulator(self):
        """A '**John Smith**' line must not get swallowed into the previous
        numbered item's continuation."""
        md = (
            "**Jane Doe**\n"
            "1. Doe took a new board role in 2025.\n"
            "\n"
            "**John Smith**\n"
            "1. Smith launched a newsletter last month.\n"
        )
        out = clean_markdown(md)
        # Both labels should appear as their own lines/blocks
        lines = out.split("\n")
        assert any(line.strip() == "**Jane Doe**" for line in lines)
        assert any(line.strip() == "**John Smith**" for line in lines)


# ---------------------------------------------------------------------------
# Paragraph soft-break joining
# ---------------------------------------------------------------------------
class TestSoftBreakJoining:
    def test_multiline_parenthetical_joins_into_one_paragraph(self):
        """A parenthetical broken across three lines must render as a single
        paragraph after cleaning."""
        md = (
            "The only trade was a 413-share sale by **director Ellen F. Siminoff** (\n"
            "indirect open-market sales through two family trusts\n"
            "), which is pre-scheduled.\n"
        )
        out = clean_markdown(md).strip()
        # Must collapse to a single line
        assert out.count("\n") == 0
        assert "**director Ellen F. Siminoff**" in out
        assert "pre-scheduled" in out

    def test_blank_line_preserves_paragraph_break(self):
        md = "First paragraph.\n\nSecond paragraph.\n"
        out = clean_markdown(md)
        # Two paragraphs separated by a blank line
        assert "First paragraph.\n\nSecond paragraph." in out


# ---------------------------------------------------------------------------
# Action item rendering
# ---------------------------------------------------------------------------
class TestActionItemRendering:
    def test_extracts_bolded_tldr(self):
        item = (
            "**Take-Two Interactive:** **Confirm SEC 8-K disclosure status with counsel.** "
            "Under the SEC's 2023 cybersecurity incident disclosure rules, material "
            "cybersecurity incidents require an 8-K within four business days of a "
            "materiality determination. Rockstar's non-material characterization..."
        )
        out = _truncate_action_item(item)
        assert out == (
            "**Take-Two Interactive:** **Confirm SEC 8-K disclosure status with counsel.**"
        )

    def test_no_ellipsis_in_output(self):
        item = (
            "**Fund ABC:** **Request Q1 2026 investor letter.** Contact IR directly "
            "to obtain the fund letter addressing tariff impact on portfolio holdings "
            "and any repositioning."
        )
        out = _truncate_action_item(item)
        assert "..." not in out
        assert "\u2026" not in out

    def test_falls_back_to_first_sentence_when_no_bold_tldr(self):
        item = (
            "**Fund ABC:** Contact the GP to confirm capital call timing. The "
            "next distribution is expected in Q3."
        )
        out = _truncate_action_item(item)
        assert out == "**Fund ABC:** Contact the GP to confirm capital call timing."

    def test_short_action_without_terminator_is_preserved(self):
        item = "**Fund ABC:** Contact the GP"
        out = _truncate_action_item(item)
        # No truncation or ellipsis
        assert out == "**Fund ABC:** Contact the GP"

    def test_raw_extractor_preserves_leading_bold(self):
        """Regression: the old extract_action_items_raw used lstrip with a
        character set that included '*', which ate the opening bold markers
        on the LLM's TL;DR header and left a dangling '**' inside the line.
        """
        md = (
            "### Action Items\n\n"
            "1. **Confirm fund allocation.** Contact GP to determine source fund.\n"
        )
        items = extract_action_items_raw(md, "fund_abc")
        assert len(items) == 1
        _, raw = items[0]
        # The opening '**' on the TL;DR must survive
        assert raw.startswith("**Confirm fund allocation.**")

    def test_full_pipeline_from_raw_to_bullet(self):
        """End-to-end: raw LLM action item -> extract -> truncate -> bullet.
        Output must be a clean '**Holding:** **TL;DR.**' with no dangling
        asterisks anywhere."""
        md = (
            "### Action Items\n\n"
            "1. **Confirm fund allocation.** Contact GP to determine source fund.\n"
        )
        items = extract_action_items_raw(md, "fund_abc")
        _, raw = items[0]
        bullet = _truncate_action_item(f"**Fund ABC:** {raw}")
        assert bullet == "**Fund ABC:** **Confirm fund allocation.**"
        # No dangling markers
        assert bullet.count("**") % 2 == 0


# ---------------------------------------------------------------------------
# PDF cover page extraction
# ---------------------------------------------------------------------------
class TestCoverFieldExtraction:
    def test_pulls_title_subtitle_and_metadata(self):
        md = (
            "# Weekly Portfolio Intelligence Memo\n"
            "### Your Organization\n"
            "**Coverage Period:** April 11 - April 18, 2026\n"
            "**Generated:** Saturday, April 18, 2026 at 05:03 PM\n"
            "\n"
            "**5 of 36 holdings with material updates**\n"
            "\n"
            "---\n"
            "\n"
            "## First real content heading\n"
            "Body paragraph.\n"
        )
        fields, remaining = _extract_cover_fields(md)
        assert fields["title"] == "Weekly Portfolio Intelligence Memo"
        assert fields["subtitle"] == "Your Organization"
        assert "April 11" in fields["coverage"]
        assert "Saturday, April 18" in fields["generated"]
        assert "holdings" in fields["summary"]
        # Body begins after the first horizontal rule
        assert remaining.startswith("## First real content heading")

    def test_returns_remaining_body_untouched_when_no_rule(self):
        md = "Just some body text with no cover structure.\n"
        fields, remaining = _extract_cover_fields(md)
        # Defaults survive
        assert fields["title"] == "Weekly Portfolio Intelligence Memo"
        assert remaining.startswith("Just some body text")


# ---------------------------------------------------------------------------
# Watch trigger filter coverage (inline + memory sources)
# ---------------------------------------------------------------------------
class TestWatchTriggerMemoFilter:
    def test_inline_stale_trigger_does_not_reach_memo(self):
        """Regression guard: an inline watch trigger with a year-old date
        (LLM slip) must be filtered out before rendering, not passed
        through just because it came from the current run's events."""
        from event_parser import StructuredEvent, WatchTrigger
        from conftest import make_config
        from memo_renderer import HoldingResult, compile_team_memo

        cfg = make_config(holding_id="h1", holding_name="Test Fund")
        stale_wt = WatchTrigger(
            check_date="2025-11-15",
            description="stale hallucinated date",
            condition="should never surface",
        )
        ev = StructuredEvent(
            holding_id="h1",
            event_type="operational_update",
            title="t",
            event_date=None,
            summary="s",
            people=[],
            sources=[],
            materiality_score=0.5,
            novelty_score=0.5,
            confidence_score=0.5,
            reason="r",
            status="new",
            story_anchor="",
            period_key="",
            stage="",
            recommended_action=None,
            watch_triggers=[stale_wt],
        )
        results = {cfg.asset_type_label: [HoldingResult(cfg, [ev], "some md")]}
        memo = compile_team_memo(results, total_holdings=1)
        assert "2025-11-15" not in memo
        assert "stale hallucinated date" not in memo
