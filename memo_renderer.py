"""
Memo renderer — compiles executive summary and team memo from selected events.

In the short term, memo rendering is a hybrid:
- If structured events are available, they're passed to Claude for prose rendering
- The markdown from the original response is used as fallback/supplement
- Output format is identical to the existing weekly_memo.py output

This preserves memo quality while making generation downstream of event selection.
"""

import logging
import re
from datetime import datetime, timedelta

from config_loader import HoldingConfig, ASSET_TYPE_ORDER, ASSET_TYPE_LABELS, ORG_NAME
from event_parser import StructuredEvent

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Holding result container
# ---------------------------------------------------------------------------
class HoldingResult:
    """Result for a single holding after event selection."""

    def __init__(
        self,
        config: HoldingConfig,
        selected_events: list[StructuredEvent],
        markdown: str,
    ):
        self.config = config
        self.selected_events = selected_events
        self.markdown = markdown  # Original markdown from Claude response


# ---------------------------------------------------------------------------
# Team memo compilation
# ---------------------------------------------------------------------------
def compile_team_memo(
    results: dict[str, list[HoldingResult]],
    total_holdings: int,
    pending_triggers: list[dict] | None = None,
    suppressed_actions: set[str] | None = None,
) -> str:
    """
    Compile the full investment team memo from holding results.

    results: {asset_type_label: [HoldingResult, ...]}
    suppressed_actions: set of action keys to exclude from Consolidated Action Items.
    """
    today = datetime.now()
    week_ago = today - timedelta(days=7)
    date_range = f"{week_ago.strftime('%B %d')} — {today.strftime('%B %d, %Y')}"
    update_count = sum(len(v) for v in results.values())

    # Collect all action items (with suppression)
    all_action_items = []
    for entries in results.values():
        for hr in entries:
            items = _extract_action_items(
                hr.markdown, hr.config.holding_name,
                holding_id=hr.config.holding_id,
                suppressed=suppressed_actions,
            )
            all_action_items.extend(items)

    lines = []
    lines.append("# Weekly Portfolio Intelligence Memo")
    lines.append(f"### {ORG_NAME}")
    lines.append(f"**Coverage Period:** {date_range}")
    lines.append(
        f"**Generated:** {today.strftime('%A, %B %d, %Y at %I:%M %p')}"
    )
    lines.append("")
    lines.append(f"**{update_count} of {total_holdings} holdings with material updates**")
    lines.append("")

    if all_action_items:
        lines.append("---")
        lines.append("## Consolidated Action Items")
        lines.append("")
        for item in all_action_items:
            lines.append(f"- {_truncate_action_item(item)}")
        lines.append("")

    lines.append("---")
    lines.append("")

    # Holdings by asset type
    rendered_labels = set()
    for asset_type in ASSET_TYPE_ORDER:
        label = ASSET_TYPE_LABELS.get(asset_type, asset_type)
        if label in results and results[label]:
            lines.append(f"# {label}")
            lines.append("")
            for hr in results[label]:
                md = inject_source_citations(hr.markdown, hr.selected_events)
                lines.append(md)
                lines.append("")
            lines.append("---")
            lines.append("")
            rendered_labels.add(label)

    # Pick up any extra labels
    for label, entries in results.items():
        if label not in rendered_labels and entries:
            lines.append(f"# {label}")
            lines.append("")
            for hr in entries:
                md = inject_source_citations(hr.markdown, hr.selected_events)
                lines.append(md)
                lines.append("")
            lines.append("---")
            lines.append("")

    # Consolidated watch triggers: merge per-holding event triggers with
    # pending memory triggers into a single chronological section.
    # Both sources pass through the same display-window filter so a
    # stale-dated inline trigger (rare but possible if the model slips)
    # cannot reach the memo.
    from run_memory import filter_triggers_for_memo

    all_triggers = []

    # Collect from this run's selected events. Default status='pending' so
    # these inline triggers are treated the same as memory-sourced ones by
    # the display filter below.
    for entries in results.values():
        for hr in entries:
            for ev in hr.selected_events:
                for wt in ev.watch_triggers:
                    all_triggers.append({
                        "check_date": wt.check_date,
                        "holding_name": hr.config.holding_name,
                        "description": wt.description,
                        "condition": wt.condition,
                        "status": "pending",
                    })

    # Merge with pending triggers from memory (already filtered upstream,
    # but re-filtering here is idempotent and keeps all logic in one place).
    if pending_triggers:
        all_triggers.extend(pending_triggers)

    # Drop any trigger outside the memo display window regardless of source
    all_triggers = filter_triggers_for_memo(all_triggers)

    if all_triggers:
        lines.append("# Watch Triggers Calendar")
        lines.append("")
        # Deduplicate by (date, holding, first 60 chars of description)
        seen = set()
        unique_triggers = []
        for t in all_triggers:
            key = (
                t.get("check_date", ""),
                t.get("holding_name", ""),
                t.get("description", "")[:60],
            )
            if key not in seen:
                seen.add(key)
                unique_triggers.append(t)

        # Group by month, sorted chronologically
        triggers_by_month: dict[str, list[dict]] = {}
        for t in unique_triggers:
            check_date = t.get("check_date", "")
            month_key = check_date[:7] if len(check_date) >= 7 else "Unknown"
            triggers_by_month.setdefault(month_key, []).append(t)

        for month in sorted(triggers_by_month.keys()):
            lines.append(f"### {month}")
            for t in sorted(triggers_by_month[month], key=lambda x: x.get("check_date", "")):
                holding = t.get("holding_name", t.get("holding_id", "Unknown"))
                lines.append(
                    f"- **[{t.get('check_date', '?')}] {holding}:** "
                    f"{t.get('description', '')} "
                    f"*(Material if: {t.get('condition', 'N/A')})*"
                )
            lines.append("")
        lines.append("---")
        lines.append("")

    # Footer
    lines.append("---")
    lines.append("")
    lines.append(
        "*This memo was generated by an AI system (Claude, Anthropic) with web search. "
        "Information should be independently verified before making investment decisions. "
        "Sources may contain errors or omissions. This document is confidential and intended "
        f"solely for {ORG_NAME} internal use.*"
    )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Executive summary compilation
# ---------------------------------------------------------------------------
def compile_executive_summary(
    results: dict[str, list[HoldingResult]],
    total_holdings: int,
    synthesis: str | None = None,
) -> str:
    """
    Compile a concise executive summary for the Principal.
    Bullet points only — key developments, no action items or key person details.
    """
    today = datetime.now()
    week_ago = today - timedelta(days=7)
    date_range = f"{week_ago.strftime('%B %d')} — {today.strftime('%B %d, %Y')}"
    update_count = sum(len(v) for v in results.values())

    lines = []
    lines.append("# Executive Summary — Portfolio Intelligence")
    lines.append(f"### {ORG_NAME}")
    lines.append(f"**Coverage Period:** {date_range}")
    lines.append(
        f"**Generated:** {today.strftime('%A, %B %d, %Y at %I:%M %p')}"
    )
    lines.append("")
    lines.append(f"**{update_count} of {total_holdings} holdings with material updates**")
    lines.append("")
    lines.append("---")
    lines.append("")

    # Portfolio-level synthesis (cross-holding connections)
    if synthesis and synthesis.strip():
        lines.append("## Portfolio Connections")
        lines.append("")
        lines.append(synthesis.strip())
        lines.append("")
        lines.append("---")
        lines.append("")

    rendered_labels = set()
    for asset_type in ASSET_TYPE_ORDER:
        label = ASSET_TYPE_LABELS.get(asset_type, asset_type)
        if label in results and results[label]:
            lines.append(f"## {label}")
            lines.append("")
            for hr in results[label]:
                _append_exec_holding(lines, hr)
            lines.append("---")
            lines.append("")
            rendered_labels.add(label)

    # Extra labels
    for label, entries in results.items():
        if label not in rendered_labels and entries:
            lines.append(f"## {label}")
            lines.append("")
            for hr in entries:
                _append_exec_holding(lines, hr)
            lines.append("---")
            lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(
        "*This memo was generated by an AI system (Claude, Anthropic) with web search. "
        "Information should be independently verified before making investment decisions.*"
    )

    return "\n".join(lines)


def _truncate_action_item(item: str) -> str:
    """Render an action item as a concise one-line bullet.

    Strategy (no ellipses):
      1. Keep the '**Holding Name:**' prefix (produced upstream).
      2. If the body opens with a bolded header (the LLM's own TL;DR),
         keep just that header and drop the explanatory paragraph that
         follows.
      3. Otherwise, keep the first sentence.
      4. If neither yields a terminator, keep the whole body untouched;
         long full-sentence actions read better than truncated ones.
    """
    prefix_match = re.match(r"(\*\*[^*]+\*\*:?\s*)", item)
    if prefix_match:
        prefix = prefix_match.group(1)
        body = item[len(prefix):]
    else:
        prefix = ""
        body = item

    body = body.strip()

    # Preferred: the LLM's own bolded TL;DR header
    tldr_match = re.match(r"\*\*([^*]+?)\*\*", body)
    if tldr_match:
        tldr = tldr_match.group(1).strip().rstrip(":").rstrip(".").strip()
        if tldr:
            return f"{prefix}**{tldr}.**"

    # Fallback: first sentence
    dot_pos = body.find(". ")
    if dot_pos != -1:
        return prefix + body[: dot_pos + 1]

    return prefix + body


# ---------------------------------------------------------------------------
# Executive summary holding formatter
# ---------------------------------------------------------------------------
def _append_exec_holding(lines: list[str], hr: "HoldingResult") -> None:
    """Format a single holding for the executive summary as clean prose."""
    name = hr.config.holding_name
    ticker = hr.config.ticker_display
    lines.append(f"### {name} ({ticker})")
    lines.append("")
    bullets = _extract_development_bullets(hr.markdown)
    for bullet in bullets:
        # Strip any residual bold markers and clean up
        clean = re.sub(r"\*\*(.+?)\*\*", r"\1", bullet)
        # Remove trailing unclosed bold
        clean = clean.replace("**", "")
        lines.append(clean)
        lines.append("")


# ---------------------------------------------------------------------------
# Source citation injection
# ---------------------------------------------------------------------------
def _normalize_for_match(text: str) -> str:
    """Lowercase, strip markdown formatting and punctuation for fuzzy matching."""
    text = text.lower()
    text = re.sub(r"\*\*|__", "", text)  # strip bold
    text = re.sub(r"[^a-z0-9\s]", " ", text)  # strip punctuation
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _word_overlap(a: str, b: str) -> float:
    """Jaccard similarity on word sets."""
    words_a = set(a.split())
    words_b = set(b.split())
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / len(words_a | words_b)


def _format_source_citation(sources: list) -> str:
    """Format source objects into an inline citation string."""
    if not sources:
        return ""
    parts = []
    for s in sources[:3]:  # Cap at 3 sources per citation
        name = s.source_name if hasattr(s, "source_name") else s.get("source_name", "")
        url = s.url if hasattr(s, "url") else s.get("url", "")
        if name and url:
            parts.append(f"[{name}]({url})")
        elif name:
            parts.append(name)
        elif url:
            parts.append(url)
    if not parts:
        return ""
    return " *(Sources: " + "; ".join(parts) + ")*"


def inject_source_citations(markdown: str, events: list) -> str:
    """
    Fuzzy-match numbered Key Development headlines to structured events
    and append inline source citations.
    """
    if not events:
        return markdown

    # Build normalized event titles for matching
    event_lookup = []
    for ev in events:
        norm = _normalize_for_match(ev.title)
        event_lookup.append((norm, ev))

    lines = markdown.split("\n")
    result = []
    for line in lines:
        stripped = line.strip()
        # Match numbered items: "1. **Title...**"
        num_match = re.match(r"^(\d+\.\s*)", stripped)
        if num_match:
            # Extract the bold headline portion for matching
            bold_match = re.search(r"\*\*(.+?)(?:\*\*|$)", stripped)
            if bold_match:
                headline = _normalize_for_match(bold_match.group(1))
                # Find best matching event
                best_score = 0.0
                best_event = None
                for norm_title, ev in event_lookup:
                    score = _word_overlap(headline, norm_title)
                    if score > best_score:
                        best_score = score
                        best_event = ev
                if best_event and best_score >= 0.35:
                    citation = _format_source_citation(best_event.sources)
                    if citation:
                        line = line.rstrip() + citation
        result.append(line)

    return "\n".join(result)


# ---------------------------------------------------------------------------
# Helpers (ported from weekly_memo.py)
# ---------------------------------------------------------------------------
def _extract_development_bullets(text: str) -> list[str]:
    """Extract key development headlines from markdown response."""
    bullets = []
    in_developments = False
    for line in text.split("\n"):
        stripped = line.strip()
        if "### Key Developments" in stripped:
            in_developments = True
            continue
        if in_developments and stripped.startswith("###"):
            break
        if in_developments:
            match = re.match(r"^(?:\d+\.\s*|\*\*\d+\.\s*)", stripped)
            if match:
                clean = re.sub(r"^(?:\d+\.\s*|\*\*\d+\.\s*)", "", stripped)
                clean = clean.rstrip("*").strip()
                if len(clean) > 300:
                    # Find the first sentence boundary after any bold header
                    header_end = clean.find(":** ")
                    search_start = header_end + 4 if header_end != -1 else 0
                    dot_pos = clean.find(". ", search_start)
                    if dot_pos != -1:
                        clean = clean[: dot_pos + 1]
                if clean:
                    bullets.append(clean)
    return bullets


_LIST_MARKER_RE = re.compile(r"^(?:[-*]\s+|\d+\.\s+)")


def extract_action_items_raw(text: str, holding_id: str) -> list[tuple[str, str]]:
    """Extract raw action items from markdown response.

    Returns list of (holding_id, raw_action_text) tuples — used by
    action_feedback.py for key computation. Strips ONLY the list marker
    prefix (``- ``, ``* ``, or ``1. ``); preserves any bold/italic
    formatting that begins the item text itself.
    """
    items = []
    in_action_section = False
    for line in text.split("\n"):
        stripped = line.strip()
        if "### Action Items" in stripped or "### Action Item" in stripped:
            in_action_section = True
            continue
        if in_action_section:
            if stripped.startswith(("###", "## ", "# ")):
                break
            if _LIST_MARKER_RE.match(stripped):
                clean = _LIST_MARKER_RE.sub("", stripped, count=1).strip()
                if clean:
                    items.append((holding_id, clean))
    return items


def _extract_action_items(text: str, holding_name: str, holding_id: str = "",
                          suppressed: set[str] | None = None) -> list[str]:
    """Extract action items from markdown response, with optional suppression.

    Args:
        text: Markdown content to scan.
        holding_name: Display name for formatting.
        holding_id: Used for suppression key computation.
        suppressed: Set of action keys to exclude.
    """
    from action_feedback import compute_action_key

    raw_items = extract_action_items_raw(text, holding_id)
    items = []
    for hid, raw_text in raw_items:
        if suppressed and compute_action_key(hid, raw_text) in suppressed:
            continue
        items.append(f"**{holding_name}:** {raw_text}")
    return items


# ---------------------------------------------------------------------------
# HTML conversion (ported from weekly_memo.py)
# ---------------------------------------------------------------------------
def markdown_to_html(md: str) -> str:
    """Simple markdown-to-HTML conversion for email rendering."""
    lines = md.split("\n")
    html_lines = []
    html_lines.append(
        '<div style="font-family: \'Helvetica Neue\', Arial, sans-serif; '
        'max-width: 800px; margin: 0 auto; padding: 20px; color: #1a1a1a; '
        'line-height: 1.4;">'
    )

    in_list = False
    for line in lines:
        stripped = line.strip()

        if not stripped:
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            # Skip empty lines — spacing is handled by element margins
            continue

        if stripped == "---":
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append(
                '<hr style="border: none; border-top: 1px solid #ccc; margin: 20px 0;">'
            )
            continue

        if stripped.startswith("# ") and not stripped.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = _inline_format(stripped[2:])
            # Asset type headers get a colored background bar
            html_lines.append(
                f'<h1 style="color: #ffffff; background-color: #1a3a5c; '
                f'padding: 6px 12px; margin-top: 28px; margin-bottom: 12px; '
                f'font-size: 14pt; letter-spacing: 0.5px;">{text}</h1>'
            )
            continue

        if stripped.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = _inline_format(stripped[3:])
            # Holding headers get a left accent border
            html_lines.append(
                f'<h2 style="color: #1a3a5c; border-left: 3px solid #1a3a5c; '
                f'padding-left: 10px; margin-top: 22px; margin-bottom: 8px;">{text}</h2>'
            )
            continue

        if stripped.startswith("### "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = _inline_format(stripped[4:])
            # Section headers within a holding get a subtle top border
            html_lines.append(
                f'<h3 style="color: #3a6a9c; margin-top: 16px; margin-bottom: 6px; '
                f'padding-top: 8px; border-top: 1px solid #e5e7eb;">{text}</h3>'
            )
            continue

        if stripped.startswith(("- ", "* ")):
            if not in_list:
                html_lines.append('<ul style="margin: 4px 0; padding-left: 20px;">')
                in_list = True
            text = _inline_format(stripped[2:])
            html_lines.append(f'<li style="margin-bottom: 3px;">{text}</li>')
            continue

        if re.match(r"^\d+\.\s", stripped):
            text = re.sub(r"^\d+\.\s*", "", stripped)
            text = _inline_format(text)
            html_lines.append(
                f"<p style='margin: 8px 0 8px 20px;'>{text}</p>"
            )
            continue

        if in_list:
            html_lines.append("</ul>")
            in_list = False

        text = _inline_format(stripped)
        if stripped.startswith("*") and stripped.endswith("*"):
            html_lines.append(
                f'<p style="color: #666; font-size: 0.9em; font-style: italic; margin: 4px 0;">{text}</p>'
            )
        else:
            html_lines.append(f'<p style="margin: 4px 0;">{text}</p>')

    if in_list:
        html_lines.append("</ul>")
    html_lines.append("</div>")
    return "\n".join(html_lines)


def _inline_format(text: str) -> str:
    """Apply bold, italic, and link inline markdown formatting."""
    # Links: [text](url)
    text = re.sub(
        r"\[([^\]]+)\]\(([^)]+)\)",
        r'<a href="\2" style="color: #2a5a8c; text-decoration: none;">\1</a>',
        text,
    )
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    return text
