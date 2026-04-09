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

from config_loader import HoldingConfig, ASSET_TYPE_ORDER, ASSET_TYPE_LABELS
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
    skipped_followups: list[dict] | None = None,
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
    lines.append("### Muir Station Capital")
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
            lines.append(f"- {item}")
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
                lines.append(hr.markdown)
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
                lines.append(hr.markdown)
                lines.append("")
            lines.append("---")
            lines.append("")

    # Watch triggers summary
    if pending_triggers:
        lines.append("# Active Watch Triggers")
        lines.append("")
        # Group by month
        triggers_by_month: dict[str, list[dict]] = {}
        for t in pending_triggers:
            check_date = t.get("check_date", "")
            month_key = check_date[:7] if len(check_date) >= 7 else "Unknown"
            triggers_by_month.setdefault(month_key, []).append(t)

        for month in sorted(triggers_by_month.keys()):
            lines.append(f"### {month}")
            for t in triggers_by_month[month]:
                holding = t.get("holding_name", t.get("holding_id", "Unknown"))
                lines.append(
                    f"- **[{t.get('check_date', '?')}] {holding}:** "
                    f"{t.get('description', '')} "
                    f"*(Material if: {t.get('condition', 'N/A')})*"
                )
            lines.append("")
        lines.append("---")
        lines.append("")

    # Unresolved follow-ups (capped by --max-followups)
    if skipped_followups:
        lines.append("# Unresolved Follow-Ups")
        lines.append("")
        lines.append(
            f"*{len(skipped_followups)} follow-up queries were not auto-resolved "
            f"due to the per-run cap. These may warrant manual review:*"
        )
        lines.append("")
        for item in skipped_followups:
            lines.append(
                f"- **{item['holding_name']}:** {item['action']}"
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
        "solely for Muir Station Capital internal use.*"
    )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Executive summary compilation
# ---------------------------------------------------------------------------
def compile_executive_summary(
    results: dict[str, list[HoldingResult]], total_holdings: int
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
    lines.append("### Muir Station Capital")
    lines.append(f"**Coverage Period:** {date_range}")
    lines.append(
        f"**Generated:** {today.strftime('%A, %B %d, %Y at %I:%M %p')}"
    )
    lines.append("")
    lines.append(f"**{update_count} of {total_holdings} holdings with material updates**")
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
                name = hr.config.holding_name
                ticker = hr.config.ticker_display
                lines.append(f"**{name} ({ticker})**")
                bullets = _extract_development_bullets(hr.markdown)
                for bullet in bullets:
                    lines.append(f"- {bullet}")
                lines.append("")
            lines.append("---")
            lines.append("")
            rendered_labels.add(label)

    # Extra labels
    for label, entries in results.items():
        if label not in rendered_labels and entries:
            lines.append(f"## {label}")
            lines.append("")
            for hr in entries:
                name = hr.config.holding_name
                ticker = hr.config.ticker_display
                lines.append(f"**{name} ({ticker})**")
                bullets = _extract_development_bullets(hr.markdown)
                for bullet in bullets:
                    lines.append(f"- {bullet}")
                lines.append("")
            lines.append("---")
            lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(
        "*This memo was generated by an AI system (Claude, Anthropic) with web search. "
        "Information should be independently verified before making investment decisions.*"
    )

    return "\n".join(lines)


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


def extract_action_items_raw(text: str, holding_id: str) -> list[tuple[str, str]]:
    """Extract raw action items from markdown response.

    Returns list of (holding_id, raw_action_text) tuples — used by
    action_feedback.py for key computation.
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
            if stripped.startswith(("- ", "* ", "1.", "2.", "3.", "4.", "5.")):
                clean = stripped.lstrip("-*0123456789. ")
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
            html_lines.append(
                f'<h1 style="color: #1a3a5c; border-bottom: 2px solid #1a3a5c; '
                f'padding-bottom: 3px; margin-top: 20px; margin-bottom: 4px;">{text}</h1>'
            )
            continue

        if stripped.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = _inline_format(stripped[3:])
            html_lines.append(
                f'<h2 style="color: #2a5a8c; margin-top: 16px; margin-bottom: 4px;">{text}</h2>'
            )
            continue

        if stripped.startswith("### "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = _inline_format(stripped[4:])
            html_lines.append(
                f'<h3 style="color: #3a6a9c; margin-top: 10px; margin-bottom: 2px;">{text}</h3>'
            )
            continue

        if stripped.startswith(("- ", "* ")):
            if not in_list:
                html_lines.append('<ul style="margin: 2px 0; padding-left: 20px;">')
                in_list = True
            text = _inline_format(stripped[2:])
            html_lines.append(f'<li style="margin-bottom: 1px;">{text}</li>')
            continue

        if re.match(r"^\d+\.\s", stripped):
            text = re.sub(r"^\d+\.\s*", "", stripped)
            text = _inline_format(text)
            html_lines.append(
                f"<p style='margin: 2px 0 2px 20px;'>{text}</p>"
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
    """Apply bold and italic inline markdown formatting."""
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    return text
