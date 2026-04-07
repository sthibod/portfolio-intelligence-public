#!/usr/bin/env python3
"""
Weekly Portfolio Intelligence Memo Generator
Muir Station Capital — Family Office

LEGACY ENTRYPOINT — preserved for backward compatibility.
The new holdings-driven pipeline lives in main.py. This file delegates to it
when run directly, but can still be imported for its original functions.

To use the new pipeline: python main.py [args]
To use the legacy pipeline: python weekly_memo.py --legacy [args]
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta

import anthropic
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Mail, Content

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MODEL = "claude-sonnet-4-6"
MAX_RETRIES = 5
RETRY_DELAY = 30  # seconds
INTER_CALL_DELAY = 5  # seconds between holdings to pace rate limits
PORTFOLIO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portfolio_combined.json")
MEMORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memo_memory.json")
MEMORY_EXPIRY_DAYS = 30  # Auto-expire memory entries older than this

# Display order and labels for asset types (v2 schema)
ASSET_TYPE_ORDER = [
    "public_equity",
    "evergreen_fund",
    "drawdown_fund",
    "direct_investment",
    "special_situation",
    "other",
]

ASSET_TYPE_LABELS = {
    "public_equity": "Public Equities",
    "evergreen_fund": "Evergreen Funds",
    "drawdown_fund": "Drawdown Funds",
    "direct_investment": "Direct / Private Investments",
    "special_situation": "Special Situations & Miscellaneous",
    "other": "Other Holdings",
}

# ---------------------------------------------------------------------------
# Prompt templates
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """\
You are a senior investment analyst at a family office. Your job is to produce a concise, actionable intelligence briefing on a single portfolio holding.

You are NOT a stock screener. You are NOT a market commentator. Do not produce generic financial news summaries, price target roundups, consensus estimate recaps, or commentary on daily price movements. If you cannot find material, actionable information, return exactly: NO MATERIAL DEVELOPMENTS

Every item you report must pass this test: Would a portfolio manager change their sizing, hedging, or thesis based on this information? If not, omit it."""

USER_PROMPT_TEMPLATE = """\
Search for material developments over the past 7 days for the following holding:

HOLDING: {holding_name}
TICKER: {ticker}
HOLDING TYPE: {holding_type}
KEY PERSONS TO MONITOR: {key_persons}
INVESTMENT CONTEXT: {investment_context}
ADDITIONAL SEARCH TERMS: {search_terms}

Search for and report ONLY the following categories of information:

1. CORPORATE DEVELOPMENTS
   Earnings releases, SEC filings (10-K, 10-Q, 8-K, S-1, S-8, proxy), capital raises, debt issuance, M&A activity, restructuring, bankruptcy, material contract wins/losses, guidance changes.

2. KEY PERSON ACTIVITY
   For each person listed above: executive changes, insider transactions (Form 4), public statements or interviews, board appointments or departures, legal/regulatory actions, compensation changes, or notable moves at prior/related entities.

3. REGULATORY & LEGAL
   Government investigations, lawsuits filed or settled, regulatory approvals or denials, sanctions, tariff impacts, policy changes directly affecting the holding.

4. THESIS-RELEVANT SECTOR DEVELOPMENTS
   Only include sector or macro developments if they DIRECTLY affect the investment context described above. Do not include generic industry news.

FORMAT YOUR RESPONSE AS FOLLOWS:

## {holding_name} ({ticker_display})

### Key Developments
[Numbered list. Each item: one sentence describing the development, followed by one sentence explaining why it matters for our position.]

### Key Person Updates
[Numbered list per person. Only include persons with material activity.]

### Action Items
[If any development warrants a follow-up action — a call, a filing review, a position adjustment — state it here. Otherwise omit this section.]

DO NOT INCLUDE:
- Daily stock price movements or technical analysis
- Analyst price target changes or consensus estimate updates
- Generic market commentary ("markets were volatile this week")
- Speculative rumors without a credible, named source
- Any information older than 7 days

{previously_reported_section}"""


PREVIOUSLY_REPORTED_TEMPLATE = """\
PREVIOUSLY REPORTED (do not repeat unless there is a material UPDATE or escalation):
{items}

The above items were covered in recent memos. Only report these again if there is a genuinely new development, status change, or escalation. Focus your reporting on NEW information not listed above."""


# ---------------------------------------------------------------------------
# Portfolio loading
# ---------------------------------------------------------------------------
def load_portfolio(path: str) -> dict:
    """Load portfolio v2 JSON and return the full dict."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def flatten_holdings(portfolio: dict) -> list[tuple[str, dict]]:
    """Return a flat list of (asset_type, holding) tuples in display order."""
    holdings = portfolio.get("holdings", [])
    # Sort by asset_type order, then by original position
    type_rank = {t: i for i, t in enumerate(ASSET_TYPE_ORDER)}
    sorted_holdings = sorted(holdings, key=lambda h: type_rank.get(h.get("asset_type", "other"), 99))
    return [(h.get("asset_type", "other"), h) for h in sorted_holdings]


# ---------------------------------------------------------------------------
# Memory system — week-over-week dedup
# ---------------------------------------------------------------------------
def load_memory(path: str) -> dict:
    """Load memo memory from JSON file. Returns empty structure if missing."""
    if not os.path.exists(path):
        return {"last_run": None, "holdings": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Expire old entries
        cutoff = (datetime.now() - timedelta(days=MEMORY_EXPIRY_DAYS)).strftime("%Y-%m-%d")
        holdings = data.get("holdings", {})
        data["holdings"] = {
            name: entry for name, entry in holdings.items()
            if entry.get("last_updated", "") >= cutoff
        }
        return data
    except (json.JSONDecodeError, KeyError):
        log.warning("Corrupt memory file at %s — starting fresh.", path)
        return {"last_run": None, "holdings": {}}


def get_prior_items(memory: dict, holding_name: str) -> list[str]:
    """Return previously reported items for a holding, or empty list."""
    entry = memory.get("holdings", {}).get(holding_name)
    if entry:
        return entry.get("reported_items", [])
    return []


def summarize_for_memory(client: anthropic.Anthropic, holding_name: str, response_text: str) -> list[str]:
    """Use Claude to distill a holding's report into short one-line memory items."""
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=1024,
            messages=[{
                "role": "user",
                "content": (
                    f"Summarize the following investment briefing for '{holding_name}' into a flat list "
                    f"of one-line items. Each item should capture one distinct development or fact "
                    f"reported, in under 120 characters. Return ONLY the list, one item per line, "
                    f"no numbering or bullets.\n\n{response_text}"
                ),
            }],
        )
        text = ""
        for block in response.content:
            if block.type == "text":
                text += block.text
        items = [line.strip() for line in text.strip().split("\n") if line.strip()]
        return items
    except Exception as e:
        log.warning("Memory summarization failed for %s: %s", holding_name, e)
        return []


def save_memory(path: str, memory: dict):
    """Write memory dict to JSON file."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(memory, f, indent=2, ensure_ascii=False)
    log.info("Memory saved to %s", path)


# ---------------------------------------------------------------------------
# Per-holding API call
# ---------------------------------------------------------------------------
def get_ticker(holding: dict) -> str:
    """Extract ticker from v2 holding, returning empty string if none."""
    return holding.get("identifiers", {}).get("ticker", "") or ""


def get_ticker_display(holding: dict) -> str:
    """Return ticker for display, or 'Private' if none."""
    ticker = get_ticker(holding)
    return ticker if ticker else "Private"


def format_key_people(people: list[dict]) -> str:
    """Format key people list for the prompt."""
    lines = []
    for p in people:
        monitor = ", ".join(p.get("monitor_for", []))
        line = f"- {p['name']}, {p['title']} (priority: {p.get('priority', 'medium')}): {p['relevance']}"
        if monitor:
            line += f" [Monitor for: {monitor}]"
        lines.append(line)
    return "\n".join(lines)


def build_investment_context_text(holding: dict) -> str:
    """Build a prose investment context string from v2 structured fields."""
    ctx = holding.get("investment_context", {})
    if isinstance(ctx, str):
        return ctx  # backward compat

    parts = []
    one_line = holding.get("description", {}).get("one_line", "")
    if one_line:
        parts.append(one_line)

    thesis = ctx.get("thesis_summary", "")
    if thesis:
        parts.append(f"Thesis: {thesis}")

    why = ctx.get("why_we_own_it", "")
    if why:
        parts.append(f"Why we own it: {why}")

    debate = ctx.get("key_debate", "")
    if debate:
        parts.append(f"Key debate: {debate}")

    risk_tags = ctx.get("risk_tags", [])
    if risk_tags:
        parts.append(f"Risk factors: {', '.join(risk_tags)}")

    return " ".join(parts) if parts else "No context provided."


def build_user_prompt(holding: dict, prior_items: list[str] | None = None) -> str:
    """Build the user prompt for a single holding, optionally injecting memory."""
    ticker = get_ticker(holding) or "N/A"
    ticker_display = get_ticker_display(holding)
    key_people = format_key_people(holding.get("key_people", []))
    search_config = holding.get("search_config", {})
    search_terms = ", ".join(search_config.get("search_terms_include", []))
    investment_context = build_investment_context_text(holding)

    if prior_items:
        items_text = "\n".join(f"- {item}" for item in prior_items)
        previously_reported_section = PREVIOUSLY_REPORTED_TEMPLATE.format(items=items_text)
    else:
        previously_reported_section = ""

    return USER_PROMPT_TEMPLATE.format(
        holding_name=holding["holding_name"],
        ticker=ticker,
        holding_type=holding.get("asset_type", "unknown"),
        key_persons=key_people,
        investment_context=investment_context,
        search_terms=search_terms,
        ticker_display=ticker_display,
        previously_reported_section=previously_reported_section,
    )


def query_holding(client: anthropic.Anthropic, holding: dict, prior_items: list[str] | None = None) -> str | None:
    """
    Call Claude API with web search for a single holding.
    Returns the response text, or None if no material developments.
    """
    user_prompt = build_user_prompt(holding, prior_items=prior_items)

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.messages.create(
                model=MODEL,
                max_tokens=4096,
                system=SYSTEM_PROMPT,
                tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
                messages=[{"role": "user", "content": user_prompt}],
            )

            # Extract text blocks from the response
            text_parts = []
            for block in response.content:
                if block.type == "text":
                    text_parts.append(block.text)
            result = "\n".join(text_parts).strip()

            if not result:
                return None

            # Check for the "no material developments" signal
            if "NO MATERIAL DEVELOPMENTS" in result.upper():
                return None

            return result

        except anthropic.RateLimitError as e:
            if attempt < MAX_RETRIES:
                # Use Retry-After header if available, otherwise exponential backoff
                retry_after = getattr(e, "response", None)
                if retry_after and hasattr(retry_after, "headers"):
                    wait = int(retry_after.headers.get("retry-after", RETRY_DELAY * attempt))
                else:
                    wait = RETRY_DELAY * attempt
                wait = max(wait, 60)  # Always wait at least 60s on rate limit
                log.warning(
                    "Rate limited on %s (attempt %d/%d). Waiting %ds...",
                    holding["holding_name"], attempt, MAX_RETRIES, wait,
                )
                time.sleep(wait)
            else:
                log.error("Rate limit exceeded for %s after %d attempts.", holding["holding_name"], MAX_RETRIES)
                raise

        except anthropic.APIError as e:
            if attempt < MAX_RETRIES:
                wait = RETRY_DELAY * attempt
                log.warning(
                    "API error on %s (attempt %d/%d): %s. Retrying in %ds...",
                    holding["holding_name"], attempt, MAX_RETRIES, e, wait,
                )
                time.sleep(wait)
            else:
                log.error("API call failed for %s after %d attempts: %s", holding["holding_name"], MAX_RETRIES, e)
                raise


# ---------------------------------------------------------------------------
# Memo compilation
# ---------------------------------------------------------------------------
def compile_memo(results: dict[str, list[tuple[dict, str]]], total_holdings: int) -> str:
    """
    Compile all results into a formatted memo.

    results: {category_label: [(holding, response_text), ...]}
    """
    today = datetime.now()
    week_ago = today - timedelta(days=7)
    date_range = f"{week_ago.strftime('%B %d')} — {today.strftime('%B %d, %Y')}"

    # Count holdings with updates
    update_count = sum(len(v) for v in results.values())

    # Collect all action items across holdings
    all_action_items = []
    for entries in results.values():
        for holding, text in entries:
            action_section = extract_action_items(text, holding["holding_name"])
            if action_section:
                all_action_items.extend(action_section)

    # Build memo
    lines = []
    lines.append(f"# Weekly Portfolio Intelligence Memo")
    lines.append(f"### Muir Station Capital")
    lines.append(f"**Coverage Period:** {date_range}")
    lines.append(f"**Generated:** {today.strftime('%A, %B %d, %Y at %I:%M %p')}")
    lines.append("")
    lines.append(f"**{update_count} of {total_holdings} holdings with material updates**")
    lines.append("")

    # Consolidated action items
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
            for holding, text in results[label]:
                lines.append(text)
                lines.append("")
            lines.append("---")
            lines.append("")
            rendered_labels.add(label)

    # Pick up any extra labels not in the standard order
    for label, entries in results.items():
        if label not in rendered_labels and entries:
            lines.append(f"# {label}")
            lines.append("")
            for holding, text in entries:
                lines.append(text)
                lines.append("")
            lines.append("---")
            lines.append("")

    # Footer
    lines.append("---")
    lines.append("")
    lines.append("*This memo was generated by an AI system (Claude, Anthropic) with web search. "
                 "Information should be independently verified before making investment decisions. "
                 "Sources may contain errors or omissions. This document is confidential and intended "
                 "solely for Muir Station Capital internal use.*")

    return "\n".join(lines)


def compile_executive_summary(results: dict[str, list[tuple[dict, str]]], total_holdings: int) -> str:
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
    lines.append(f"**Generated:** {today.strftime('%A, %B %d, %Y at %I:%M %p')}")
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
            for holding, text in results[label]:
                name = holding["holding_name"]
                ticker = get_ticker_display(holding)
                lines.append(f"**{name} ({ticker})**")
                bullets = _extract_development_bullets(text)
                for bullet in bullets:
                    lines.append(f"- {bullet}")
                lines.append("")
            lines.append("---")
            lines.append("")
            rendered_labels.add(label)

    # Pick up extra labels
    for label, entries in results.items():
        if label not in rendered_labels and entries:
            lines.append(f"## {label}")
            lines.append("")
            for holding, text in entries:
                name = holding["holding_name"]
                ticker = get_ticker_display(holding)
                lines.append(f"**{name} ({ticker})**")
                bullets = _extract_development_bullets(text)
                for bullet in bullets:
                    lines.append(f"- {bullet}")
                lines.append("")
            lines.append("---")
            lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("*This memo was generated by an AI system (Claude, Anthropic) with web search. "
                 "Information should be independently verified before making investment decisions.*")

    return "\n".join(lines)


def _extract_development_bullets(text: str) -> list[str]:
    """
    Extract key development headlines from a holding's response.
    Pulls the first sentence from numbered items in the Key Developments section.
    """
    import re
    bullets = []
    in_developments = False
    for line in text.split("\n"):
        stripped = line.strip()
        if "### Key Developments" in stripped:
            in_developments = True
            continue
        if in_developments and stripped.startswith("###"):
            break  # Hit next section
        if in_developments:
            # Match numbered items or bold-prefixed items
            match = re.match(r"^(?:\d+\.\s*|\*\*\d+\.\s*)", stripped)
            if match:
                # Take the line, strip numbering and bold markers
                clean = re.sub(r"^(?:\d+\.\s*|\*\*\d+\.\s*)", "", stripped)
                clean = clean.rstrip("*").strip()
                # Take first sentence if long
                if ". " in clean and len(clean) > 150:
                    clean = clean[:clean.index(". ") + 1]
                if clean:
                    bullets.append(clean)
    return bullets


def extract_action_items(text: str, holding_name: str) -> list[str]:
    """Extract action items from a holding's response text."""
    items = []
    in_action_section = False
    for line in text.split("\n"):
        stripped = line.strip()
        if "### Action Items" in stripped or "### Action Item" in stripped:
            in_action_section = True
            continue
        if in_action_section:
            if stripped.startswith("###") or stripped.startswith("## ") or stripped.startswith("# "):
                break
            if stripped.startswith(("- ", "* ", "1.", "2.", "3.", "4.", "5.")):
                # Prefix with holding name for context
                clean = stripped.lstrip("-*0123456789. ")
                items.append(f"**{holding_name}:** {clean}")
    return items


# ---------------------------------------------------------------------------
# Email delivery
# ---------------------------------------------------------------------------

def markdown_to_html(md: str) -> str:
    """Simple markdown-to-HTML conversion for email rendering."""
    import re

    lines = md.split("\n")
    html_lines = []
    html_lines.append(
        '<div style="font-family: \'Helvetica Neue\', Arial, sans-serif; '
        'max-width: 800px; margin: 0 auto; padding: 20px; color: #1a1a1a; '
        'line-height: 1.6;">'
    )

    in_list = False
    for line in lines:
        stripped = line.strip()

        if not stripped:
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append("<br>")
            continue

        if stripped == "---":
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append('<hr style="border: none; border-top: 1px solid #ccc; margin: 20px 0;">')
            continue

        if stripped.startswith("# ") and not stripped.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = stripped[2:]
            text = _inline_format(text)
            html_lines.append(f'<h1 style="color: #1a3a5c; border-bottom: 2px solid #1a3a5c; '
                              f'padding-bottom: 5px; margin-top: 30px;">{text}</h1>')
            continue

        if stripped.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = stripped[3:]
            text = _inline_format(text)
            html_lines.append(f'<h2 style="color: #2a5a8c; margin-top: 25px;">{text}</h2>')
            continue

        if stripped.startswith("### "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            text = stripped[4:]
            text = _inline_format(text)
            html_lines.append(f'<h3 style="color: #3a6a9c; margin-top: 15px;">{text}</h3>')
            continue

        if stripped.startswith(("- ", "* ")):
            if not in_list:
                html_lines.append('<ul style="margin: 5px 0;">')
                in_list = True
            text = stripped[2:]
            text = _inline_format(text)
            html_lines.append(f"<li>{text}</li>")
            continue

        if re.match(r"^\d+\.\s", stripped):
            text = re.sub(r"^\d+\.\s*", "", stripped)
            text = _inline_format(text)
            html_lines.append(f"<p style='margin: 5px 0 5px 20px;'>{text}</p>")
            continue

        if in_list:
            html_lines.append("</ul>")
            in_list = False

        text = _inline_format(stripped)
        if stripped.startswith("*") and stripped.endswith("*"):
            html_lines.append(f'<p style="color: #666; font-size: 0.9em; font-style: italic;">{text}</p>')
        else:
            html_lines.append(f"<p>{text}</p>")

    if in_list:
        html_lines.append("</ul>")
    html_lines.append("</div>")
    return "\n".join(html_lines)


def _inline_format(text: str) -> str:
    """Apply bold and italic inline markdown formatting."""
    import re
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    return text


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Weekly Portfolio Intelligence Memo Generator")
    parser.add_argument("--test", action="store_true", help="Run only the first 3 holdings for testing")
    parser.add_argument("--holding", type=str, help="Run a single named holding for debugging")
    parser.add_argument("--no-email", action="store_true", help="Skip email delivery (print memo to stdout)")
    parser.add_argument("--output", type=str, help="Save team memo to a file")
    parser.add_argument("--no-memory", action="store_true", help="Skip memory loading/saving (fresh run)")
    parser.add_argument("--reset-memory", action="store_true", help="Clear memory file before running")
    args = parser.parse_args()

    # Load env vars (support .env file via dotenv if available)
    try:
        from dotenv import load_dotenv
        load_dotenv(override=True)
    except ImportError:
        pass

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        log.error("ANTHROPIC_API_KEY not set.")
        sys.exit(1)

    sendgrid_key = os.environ.get("SENDGRID_API_KEY")
    recipients_str = os.environ.get("MEMO_RECIPIENTS", "")
    from_email = os.environ.get("MEMO_FROM_EMAIL", "")

    if not args.no_email:
        if not sendgrid_key:
            log.error("SENDGRID_API_KEY not set. Use --no-email to skip email delivery.")
            sys.exit(1)
        if not recipients_str:
            log.error("MEMO_RECIPIENTS not set.")
            sys.exit(1)
        if not from_email:
            log.error("MEMO_FROM_EMAIL not set.")
            sys.exit(1)

    recipients = [r.strip() for r in recipients_str.split(",") if r.strip()]

    # Load portfolio
    log.info("Loading portfolio from %s", PORTFOLIO_FILE)
    portfolio = load_portfolio(PORTFOLIO_FILE)
    all_holdings = flatten_holdings(portfolio)
    total_holdings = len(all_holdings)
    log.info("Loaded %d holdings (schema v%s).", total_holdings, portfolio.get("version", "1"))

    # Filter holdings based on flags
    if args.holding:
        query = args.holding.lower()
        match = []
        for asset_type, h in all_holdings:
            searchable = [
                h.get("holding_name", ""),
                h.get("display_name", ""),
                h.get("holding_id", ""),
            ] + h.get("aliases", [])
            if any(query in s.lower() for s in searchable):
                match.append((asset_type, h))
        if not match:
            log.error("No holding found matching '%s'.", args.holding)
            sys.exit(1)
        all_holdings = match
        log.info("Filtering to %d holding(s) matching '%s'.", len(match), args.holding)
    elif args.test:
        all_holdings = all_holdings[:3]
        log.info("Test mode: processing first 3 holdings only.")

    # Load memory for week-over-week dedup
    use_memory = not args.no_memory
    if args.reset_memory and os.path.exists(MEMORY_FILE):
        os.remove(MEMORY_FILE)
        log.info("Memory file cleared.")

    memory = load_memory(MEMORY_FILE) if use_memory else {"last_run": None, "holdings": {}}
    if use_memory and memory["last_run"]:
        log.info("Loaded memory from %s (%d holdings tracked).", memory["last_run"], len(memory["holdings"]))

    # Initialize Anthropic client
    client = anthropic.Anthropic(api_key=api_key)

    # Process each holding one at a time
    results: dict[str, list[tuple[dict, str]]] = {}
    skipped = 0

    for i, (asset_type, holding) in enumerate(all_holdings, 1):
        name = holding["holding_name"]
        ticker = get_ticker_display(holding)
        prior_items = get_prior_items(memory, name) if use_memory else []
        if prior_items:
            log.info("[%d/%d] Processing: %s (%s) [%d prior items in memory]...",
                     i, len(all_holdings), name, ticker, len(prior_items))
        else:
            log.info("[%d/%d] Processing: %s (%s)...", i, len(all_holdings), name, ticker)

        try:
            response_text = query_holding(client, holding, prior_items=prior_items)
        except Exception as e:
            log.error("[%d/%d] FAILED: %s -- %s", i, len(all_holdings), name, e)
            continue

        if response_text is None:
            log.info("[%d/%d] No material developments: %s", i, len(all_holdings), name)
            skipped += 1
            continue

        log.info("[%d/%d] Material updates found: %s", i, len(all_holdings), name)
        label = ASSET_TYPE_LABELS.get(asset_type, asset_type)
        if label not in results:
            results[label] = []
        results[label].append((holding, response_text))

        # Pace API calls to stay within rate limits
        if i < len(all_holdings):
            time.sleep(INTER_CALL_DELAY)

    update_count = sum(len(v) for v in results.values())
    log.info("Processing complete. %d holdings with updates, %d skipped.", update_count, skipped)

    # Compile both outputs
    team_memo = compile_memo(results, total_holdings)
    exec_summary = compile_executive_summary(results, total_holdings)

    # Update memory with this run's reported items
    if use_memory and results:
        log.info("Updating memory with reported items...")
        memory["last_run"] = datetime.now().strftime("%Y-%m-%d")
        for entries in results.values():
            for holding, text in entries:
                name = holding["holding_name"]
                new_items = summarize_for_memory(client, name, text)
                # Merge with existing items (keep old + add new, dedup)
                existing = set(memory.get("holdings", {}).get(name, {}).get("reported_items", []))
                merged = list(existing | set(new_items))
                memory.setdefault("holdings", {})[name] = {
                    "last_updated": datetime.now().strftime("%Y-%m-%d"),
                    "reported_items": merged,
                }
                time.sleep(INTER_CALL_DELAY)
        save_memory(MEMORY_FILE, memory)

    # Output
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(team_memo)
        log.info("Team memo saved to %s", args.output)
        # Also save exec summary alongside
        exec_output = args.output.replace(".md", "_executive.md").replace(".html", "_executive.html")
        if exec_output == args.output:
            exec_output = args.output + "_executive"
        with open(exec_output, "w", encoding="utf-8") as f:
            f.write(exec_summary)
        log.info("Executive summary saved to %s", exec_output)

    if args.no_email:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print("\n=== EXECUTIVE SUMMARY ===\n")
        print(exec_summary)
        print("\n=== INVESTMENT TEAM MEMO ===\n")
        print(team_memo)
    else:
        today = datetime.now()
        log.info("Sending memos to: %s", ", ".join(recipients))
        try:
            sg = SendGridAPIClient(sendgrid_key)

            # Send executive summary
            exec_subject = f"Executive Summary - {today.strftime('%B %d, %Y')}"
            exec_html = markdown_to_html(exec_summary)
            exec_msg = Mail(
                from_email=from_email,
                to_emails=recipients,
                subject=exec_subject,
                html_content=Content("text/html", exec_html),
            )
            resp = sg.send(exec_msg)
            log.info("Executive summary response: status=%d body=%s", resp.status_code, resp.body)
            if not (200 <= resp.status_code < 300):
                log.error("Executive summary delivery failed (status %d).", resp.status_code)

            # Brief pause between sends
            time.sleep(2)

            # Send team memo
            team_subject = f"Weekly Portfolio Memo - {today.strftime('%B %d, %Y')}"
            team_html = markdown_to_html(team_memo)
            team_msg = Mail(
                from_email=from_email,
                to_emails=recipients,
                subject=team_subject,
                html_content=Content("text/html", team_html),
            )
            resp = sg.send(team_msg)
            log.info("Team memo response: status=%d body=%s", resp.status_code, resp.body)
            if not (200 <= resp.status_code < 300):
                log.error("Team memo delivery failed (status %d).", resp.status_code)
                sys.exit(1)
        except Exception as e:
            log.error("Email delivery failed: %s", e)
            sys.exit(1)

    # Archive both outputs
    archive_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "archive")
    os.makedirs(archive_dir, exist_ok=True)
    date_str = datetime.now().strftime('%Y-%m-%d')
    archive_path = os.path.join(archive_dir, f"memo_{date_str}.md")
    exec_archive_path = os.path.join(archive_dir, f"executive_summary_{date_str}.md")
    with open(archive_path, "w", encoding="utf-8") as f:
        f.write(team_memo)
    with open(exec_archive_path, "w", encoding="utf-8") as f:
        f.write(exec_summary)
    log.info("Archived team memo to %s", archive_path)
    log.info("Archived executive summary to %s", exec_archive_path)


if __name__ == "__main__":
    # Delegate to new pipeline unless --legacy flag is passed
    if "--legacy" in sys.argv:
        sys.argv.remove("--legacy")
        main()
    else:
        from main import main as new_main
        new_main()
