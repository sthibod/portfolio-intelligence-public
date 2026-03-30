#!/usr/bin/env python3
"""
Weekly Portfolio Intelligence Memo Generator
Muir Station Capital — Family Office

Reads portfolio holdings, searches for material developments via Claude API
with web search, compiles a formatted memo, and emails via SendGrid.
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

# Category display order for the memo
CATEGORY_ORDER = [
    "Public Equities",
    "Evergreen Funds",
    "Drawdown Funds",
    "Direct Investments (Part 1)",
    "Direct Investments (Part 2)",
    "Miscellaneous & Special Situations",
]

# Map portfolio categories to memo section headers
CATEGORY_LABELS = {
    "Public Equities": "Public Equities & Funds",
    "Evergreen Funds": "Evergreen Funds",
    "Drawdown Funds": "Drawdown Funds",
    "Direct Investments (Part 1)": "Direct / Private Investments",
    "Direct Investments (Part 2)": "Direct / Private Investments (cont.)",
    "Miscellaneous & Special Situations": "Special Situations & Miscellaneous",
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
- Any information older than 7 days"""


# ---------------------------------------------------------------------------
# Portfolio loading
# ---------------------------------------------------------------------------
def load_portfolio(path: str) -> dict:
    """Load portfolio JSON and return the full dict keyed by category."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def flatten_holdings(portfolio: dict) -> list[dict]:
    """Return a flat list of (category, holding) tuples in display order."""
    result = []
    for cat in CATEGORY_ORDER:
        if cat in portfolio:
            for h in portfolio[cat]:
                result.append((cat, h))
    # Pick up any categories not in CATEGORY_ORDER
    for cat in portfolio:
        if cat not in CATEGORY_ORDER:
            for h in portfolio[cat]:
                result.append((cat, h))
    return result


# ---------------------------------------------------------------------------
# Per-holding API call
# ---------------------------------------------------------------------------
def format_key_persons(persons: list[dict]) -> str:
    """Format key persons list for the prompt."""
    lines = []
    for p in persons:
        lines.append(f"- {p['name']}, {p['title']}: {p['relevance']}")
    return "\n".join(lines)


def build_user_prompt(holding: dict) -> str:
    """Build the user prompt for a single holding."""
    ticker = holding.get("ticker") or "N/A (private)"
    ticker_display = ticker if ticker and ticker != "N/A (private)" else "Private"
    key_persons = format_key_persons(holding.get("key_persons", []))
    search_terms = ", ".join(holding.get("search_terms", []))

    return USER_PROMPT_TEMPLATE.format(
        holding_name=holding["holding_name"],
        ticker=ticker or "N/A",
        holding_type=holding.get("holding_type", "unknown"),
        key_persons=key_persons,
        investment_context=holding.get("investment_context", "No context provided."),
        search_terms=search_terms,
        ticker_display=ticker_display,
    )


def query_holding(client: anthropic.Anthropic, holding: dict) -> str | None:
    """
    Call Claude API with web search for a single holding.
    Returns the response text, or None if no material developments.
    """
    user_prompt = build_user_prompt(holding)

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.messages.create(
                model=MODEL,
                max_tokens=4096,
                system=SYSTEM_PROMPT,
                tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 10}],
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

    # Holdings by category
    for cat in CATEGORY_ORDER:
        label = CATEGORY_LABELS.get(cat, cat)
        if label in results and results[label]:
            lines.append(f"# {label}")
            lines.append("")
            for holding, text in results[label]:
                lines.append(text)
                lines.append("")
            lines.append("---")
            lines.append("")

    # Pick up any extra categories
    for label, entries in results.items():
        if label not in CATEGORY_LABELS.values() and entries:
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
def send_email(memo: str, recipients: list[str], from_email: str, sendgrid_key: str):
    """Send the memo via SendGrid."""
    today = datetime.now()
    subject = f"Weekly Portfolio Memo — {today.strftime('%B %d, %Y')}"

    # Convert markdown to basic HTML for email
    html_body = markdown_to_html(memo)

    message = Mail(
        from_email=from_email,
        to_emails=recipients,
        subject=subject,
        html_content=Content("text/html", html_body),
    )

    sg = SendGridAPIClient(sendgrid_key)
    response = sg.send(message)
    log.info("Email sent. Status: %s", response.status_code)
    return response.status_code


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
    parser.add_argument("--output", type=str, help="Save memo to a file")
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
    log.info("Loaded %d holdings across %d categories.", total_holdings, len(portfolio))

    # Filter holdings based on flags
    if args.holding:
        match = [(cat, h) for cat, h in all_holdings if args.holding.lower() in h["holding_name"].lower()]
        if not match:
            log.error("No holding found matching '%s'.", args.holding)
            sys.exit(1)
        all_holdings = match
        log.info("Filtering to %d holding(s) matching '%s'.", len(match), args.holding)
    elif args.test:
        all_holdings = all_holdings[:3]
        log.info("Test mode: processing first 3 holdings only.")

    # Initialize Anthropic client
    client = anthropic.Anthropic(api_key=api_key)

    # Process each holding one at a time
    results: dict[str, list[tuple[dict, str]]] = {}
    skipped = 0

    for i, (category, holding) in enumerate(all_holdings, 1):
        name = holding["holding_name"]
        ticker = holding.get("ticker") or "Private"
        log.info("[%d/%d] Processing: %s (%s)...", i, len(all_holdings), name, ticker)

        try:
            response_text = query_holding(client, holding)
        except Exception as e:
            log.error("[%d/%d] FAILED: %s — %s", i, len(all_holdings), name, e)
            continue

        if response_text is None:
            log.info("[%d/%d] No material developments: %s", i, len(all_holdings), name)
            skipped += 1
            continue

        log.info("[%d/%d] Material updates found: %s", i, len(all_holdings), name)
        label = CATEGORY_LABELS.get(category, category)
        if label not in results:
            results[label] = []
        results[label].append((holding, response_text))

        # Pace API calls to stay within rate limits
        if i < len(all_holdings):
            time.sleep(INTER_CALL_DELAY)

    update_count = sum(len(v) for v in results.values())
    log.info("Processing complete. %d holdings with updates, %d skipped.", update_count, skipped)

    # Compile memo
    memo = compile_memo(results, total_holdings)

    # Output
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(memo)
        log.info("Memo saved to %s", args.output)

    if args.no_email:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print("\n" + memo)
    else:
        log.info("Sending memo to: %s", ", ".join(recipients))
        try:
            status = send_email(memo, recipients, from_email, sendgrid_key)
            if 200 <= status < 300:
                log.info("Memo delivered successfully.")
            else:
                log.error("Email delivery returned status %d.", status)
                sys.exit(1)
        except Exception as e:
            log.error("Email delivery failed: %s", e)
            sys.exit(1)

    # Also save a local copy
    archive_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "archive")
    os.makedirs(archive_dir, exist_ok=True)
    archive_path = os.path.join(archive_dir, f"memo_{datetime.now().strftime('%Y-%m-%d')}.md")
    with open(archive_path, "w", encoding="utf-8") as f:
        f.write(memo)
    log.info("Archived memo to %s", archive_path)


if __name__ == "__main__":
    main()
