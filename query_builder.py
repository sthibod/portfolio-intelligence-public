"""
Query builder — assembles prompts from HoldingConfig fields using
strategy-specific profiles.

Each search strategy (public_equity, fund, private_company, special_situation)
produces a different prompt structure emphasizing different event types,
recency windows, and source hints.
"""

import logging
from config_loader import HoldingConfig

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# System prompt (shared across all strategies)
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """\
You are a senior investment analyst at a family office. Your job is to produce a concise, actionable intelligence briefing on a single portfolio holding.

You are NOT a stock screener. You are NOT a market commentator. Do not produce generic financial news summaries, price target roundups, consensus estimate recaps, or commentary on daily price movements. If you cannot find material, actionable information, return exactly: NO MATERIAL DEVELOPMENTS

Every item you report must pass this test: Would a portfolio manager change their sizing, hedging, or thesis based on this information? If not, omit it.

IMPORTANT — STRUCTURED OUTPUT REQUIREMENT:
You must return TWO sections in your response:

1. A fenced JSON block (```json ... ```) containing structured events (schema below).
2. The standard markdown briefing (Key Developments, Key Person Updates, Action Items).

STRUCTURED EVENT SCHEMA (return as a JSON array):
```
[
  {
    "event_type": "<from allowed types>",
    "title": "<short headline, max 120 chars>",
    "event_date": "<YYYY-MM-DD or null if unknown>",
    "summary": "<2-3 sentence description>",
    "people": ["<name1>", "<name2>"],
    "sources": [{"url": "<url>", "source_name": "<name>", "source_type": "<primary|regulatory|major_financial_press|trade_press|database|company_blog|low_confidence>"}],
    "materiality_score": <0.0-1.0>,
    "novelty_score": <0.0-1.0>,
    "confidence_score": <0.0-1.0>,
    "reason": "<why this matters for our position>",
    "status": "<new|ongoing|escalated>",
    "recommended_action": "<optional action item or null>"
  }
]
```

If no material developments, return an empty JSON array `[]` followed by: NO MATERIAL DEVELOPMENTS"""


# ---------------------------------------------------------------------------
# Strategy profiles
# ---------------------------------------------------------------------------
STRATEGY_PROFILES = {
    "public_equity": {
        "search_categories": """\
1. CORPORATE DEVELOPMENTS
   Earnings releases, SEC/SEDAR filings (10-K, 10-Q, 8-K, S-1, proxy), capital raises, debt issuance, M&A activity, restructuring, material contract wins/losses, guidance changes, dividend actions.

2. KEY PERSON ACTIVITY
   Executive changes, insider transactions (Form 4), public statements, board appointments or departures, compensation changes.

3. REGULATORY & LEGAL
   Government investigations, lawsuits, regulatory approvals/denials, sanctions, tariff impacts, policy changes directly affecting the holding.

4. THESIS-RELEVANT SECTOR DEVELOPMENTS
   Only sector/macro developments with DIRECT impact on the investment context. No generic industry news.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize SEC EDGAR, exchange filings, and major financial press.",
    },
    "fund": {
        "search_categories": """\
1. GP / FIRM-LEVEL NEWS
   Leadership changes, key departures, fundraising activity, new fund launches, AUM changes, firm restructuring, regulatory actions.

2. FUND-SPECIFIC DEVELOPMENTS
   Capital calls, distributions, NAV updates, strategy shifts, portfolio company exits, write-downs, governance issues.

3. KEY PERSON ACTIVITY
   GP team changes, senior departures/hires, public commentary on strategy or market outlook.

4. REGULATORY & LEGAL
   SEC/FCA investigations, compliance issues, LP disputes, fund restructuring.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize GP websites, PitchBook, Preqin, industry databases, and financial press.",
    },
    "private_company": {
        "search_categories": """\
1. CORPORATE DEVELOPMENTS
   Financing rounds, revenue milestones, product launches, partnerships, customer wins/losses, operational milestones, restructuring, layoffs.

2. KEY PERSON ACTIVITY
   Executive changes, founder departures, board changes, public statements, notable career moves.

3. REGULATORY & LEGAL
   FDA approvals/denials, patent actions, government investigations, lawsuits, regulatory changes affecting the company.

4. THESIS-RELEVANT SECTOR DEVELOPMENTS
   Only sector developments with DIRECT impact on the company's competitive position or market.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize Crunchbase, PitchBook, trade press, company press releases, and regulatory filings.",
    },
    "special_situation": {
        "search_categories": """\
1. INSTRUMENT-SPECIFIC TRIGGERS
   Litigation updates, capital structure changes, deadline approaches, payout decisions, restructuring, enforcement actions, terms changes.

2. KEY PERSON / COUNTERPARTY ACTIVITY
   Decision-maker changes, public statements, strategic actions by counterparties that affect our position.

3. REGULATORY & LEGAL
   Court rulings, regulatory actions, compliance changes, settlement activity.

4. MARKET / SECTOR CONTEXT
   Only developments that directly affect the value or resolution timeline of this specific instrument.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize regulatory filings, legal databases, counterparty press releases, and industry-specific sources.",
    },
}

# Map search_strategy field values to profile keys
STRATEGY_MAP = {
    "public_equity_standard": "public_equity",
    "direct_investment_standard": "private_company",
    "drawdown_fund_standard": "fund",
    "evergreen_fund_standard": "fund",
    "special_situation_standard": "special_situation",
}


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------
def get_strategy_profile(config: HoldingConfig) -> dict:
    """Select the search strategy profile for a holding."""
    profile_key = STRATEGY_MAP.get(config.search_strategy, "private_company")
    return STRATEGY_PROFILES[profile_key]


def _format_key_people(people: list[dict]) -> str:
    """Format key people list for the prompt."""
    if not people:
        return "None specified."
    lines = []
    for p in people:
        monitor = ", ".join(p.get("monitor_for", []))
        line = (
            f"- {p['name']}, {p.get('title', 'N/A')} "
            f"(priority: {p.get('priority', 'medium')}): "
            f"{p.get('relevance', 'No relevance note.')}"
        )
        if monitor:
            line += f" [Monitor for: {monitor}]"
        lines.append(line)
    return "\n".join(lines)


def _format_investment_context(config: HoldingConfig) -> str:
    """Build investment context text from structured fields."""
    parts = []
    if config.description_one_line:
        parts.append(config.description_one_line)
    if config.thesis_summary:
        parts.append(f"Thesis: {config.thesis_summary}")
    if config.why_we_own_it:
        parts.append(f"Why we own it: {config.why_we_own_it}")
    if config.key_debate:
        parts.append(f"Key debate: {config.key_debate}")
    if config.risk_tags:
        parts.append(f"Risk factors: {', '.join(config.risk_tags)}")
    return " ".join(parts) if parts else "No context provided."


def _format_search_guidance(config: HoldingConfig) -> str:
    """Build search guidance block from config fields."""
    parts = []

    if config.search_terms_include:
        parts.append(f"SEARCH TERMS: {', '.join(config.search_terms_include)}")

    if config.search_terms_exclude:
        parts.append(
            f"EXCLUDE TERMS (do not search for or report on): "
            f"{', '.join(config.search_terms_exclude)}"
        )

    if config.disambiguation_terms:
        parts.append(
            f"DISAMBIGUATION (use these to narrow to the correct entity): "
            f"{', '.join(config.disambiguation_terms)}"
        )

    if config.preferred_source_domains:
        parts.append(
            f"PREFERRED SOURCES: {', '.join(config.preferred_source_domains)}"
        )

    return "\n".join(parts)


def _format_event_type_priorities(config: HoldingConfig) -> str:
    """Format event type priorities from monitoring profile."""
    parts = []
    if config.priority_event_types:
        parts.append(
            f"HIGH-PRIORITY EVENT TYPES (always report if found): "
            f"{', '.join(config.priority_event_types)}"
        )
    if config.secondary_event_types:
        parts.append(
            f"SECONDARY EVENT TYPES (report if material): "
            f"{', '.join(config.secondary_event_types)}"
        )
    return "\n".join(parts)


PREVIOUSLY_REPORTED_TEMPLATE = """\
PREVIOUSLY REPORTED (do not repeat unless there is a material UPDATE or escalation):
{items}

The above items were covered in recent memos. Only report these again if there is a genuinely new development, status change, or escalation. Focus your reporting on NEW information not listed above."""


def build_prompt(
    config: HoldingConfig,
    prior_items: list[str] | None = None,
) -> str:
    """
    Build the full user prompt for a holding using its config and strategy profile.

    Returns the assembled prompt string. Also logs a summary of the query inputs.
    """
    profile = get_strategy_profile(config)

    # Recency window from monitoring profile
    recency = config.recency_days
    recency_instruction = profile["recency_instruction"].format(recency_days=recency)

    # Assemble sections
    sections = []

    # Header
    sections.append(f"HOLDING: {config.holding_name}")
    sections.append(f"TICKER: {config.ticker or 'N/A'}")
    sections.append(f"TYPE: {config.asset_type} / {config.subtype or 'general'}")
    if config.aliases:
        sections.append(f"ALIASES: {', '.join(config.aliases)}")
    sections.append("")

    # Recency
    sections.append(recency_instruction)
    sections.append("")

    # Investment context
    sections.append("INVESTMENT CONTEXT:")
    sections.append(_format_investment_context(config))
    sections.append("")

    # Key people
    if config.enable_person_monitoring and config.key_people:
        sections.append("KEY PERSONS TO MONITOR:")
        sections.append(_format_key_people(config.key_people))
        sections.append("")

    # Search guidance
    search_guidance = _format_search_guidance(config)
    if search_guidance:
        sections.append("SEARCH GUIDANCE:")
        sections.append(search_guidance)
        sections.append("")

    # Event type priorities
    event_priorities = _format_event_type_priorities(config)
    if event_priorities:
        sections.append("EVENT PRIORITIES:")
        sections.append(event_priorities)
        sections.append("")

    # Source hints from strategy
    sections.append(f"SOURCE GUIDANCE: {profile['source_hints']}")
    sections.append("")

    # Search categories (strategy-specific)
    sections.append("Search for and report ONLY the following categories:")
    sections.append("")
    sections.append(profile["search_categories"])
    sections.append("")

    # Output format
    sections.append(
        "FORMAT YOUR RESPONSE with a ```json block of structured events "
        "followed by the markdown briefing:"
    )
    sections.append("")
    sections.append(f"## {config.holding_name} ({config.ticker_display})")
    sections.append("")
    sections.append("### Key Developments")
    sections.append(
        "[Numbered list. Each item: one sentence describing the development, "
        "followed by one sentence explaining why it matters for our position.]"
    )
    sections.append("")
    sections.append("### Key Person Updates")
    sections.append(
        "[Numbered list per person. Only include persons with material activity.]"
    )
    sections.append("")
    sections.append("### Action Items")
    sections.append(
        "[If any development warrants a follow-up action, state it here. "
        "Otherwise omit this section.]"
    )
    sections.append("")
    sections.append("DO NOT INCLUDE:")
    sections.append("- Daily stock price movements or technical analysis")
    sections.append("- Analyst price target changes or consensus estimates")
    sections.append("- Generic market commentary")
    sections.append("- Speculative rumors without a credible, named source")
    sections.append(f"- Any information older than {recency} days")
    sections.append("")

    # Previously reported items (legacy memory injection)
    if prior_items:
        items_text = "\n".join(f"- {item}" for item in prior_items)
        sections.append(
            PREVIOUSLY_REPORTED_TEMPLATE.format(items=items_text)
        )

    prompt = "\n".join(sections)

    # Log summary
    log.debug(
        "Built prompt for %s: strategy=%s, recency=%dd, %d search terms, "
        "%d key people, %d prior items",
        config.holding_id,
        config.search_strategy,
        recency,
        len(config.search_terms_include),
        len(config.key_people),
        len(prior_items) if prior_items else 0,
    )

    return prompt
