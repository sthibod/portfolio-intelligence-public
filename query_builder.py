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

You are NOT a stock screener. You are NOT a market commentator. Do not produce generic financial news summaries, price target roundups, consensus estimate recaps, or commentary on daily price movements.

Every item you report must pass this test: Would a portfolio manager change their sizing, hedging, or thesis based on this information? If not, omit it.

SECTOR vs. AMBIENT: A sector-level event is reportable when it is discrete — a specific actor took a specific action on a specific date (e.g., a regulator issues a ruling, a government agency commits funding, a competitor launches a product). Ambient conditions — commodity price levels, broad market sentiment, index performance, macroeconomic trends, analyst commentary on industry direction — are NOT events. Do not report them as Key Developments, even if they are thesis-relevant. If an ambient condition is necessary context for a discrete event, mention it briefly within that event's description, not as a standalone item.

Do not narrate your search process. Do not include preamble like "I'll run multiple searches" or "I now have sufficient data." Do not reference the lookback window, coverage period, briefing date, or recency window in your output — the memo header already states the coverage period. Do not include subheadings like "Intelligence Briefing — 45-Day Window" or "Briefing Period: ..." — begin each holding with the Key Developments section directly. Begin your response directly with the fenced JSON block.

IMPORTANT — STRUCTURED OUTPUT REQUIREMENT:
You must return TWO sections in your response:

1. A fenced JSON block (```json ... ```) containing structured events (schema below). You MUST close the fence with ``` on its own line.
2. The standard markdown briefing (Key Developments, Key Person Updates, Action Items, Watch Triggers).

STRUCTURED EVENT SCHEMA (return as a JSON array):
```
[
  {
    "event_type": "<earnings|sec_filing|insider_transaction|executive_change|board_change|m_and_a|financing|regulatory_action|litigation|operational_update|capital_structure|fundraising|personnel_turnover|strategy_shift|valuation_mark|distribution|capital_call|governance_issue|sector_signal|other>",
    "title": "<short headline, max 120 chars>",
    "event_date": "<YYYY-MM-DD or null if unknown>",
    "summary": "<2-3 sentence description>",
    "people": ["<name1>", "<name2>"],
    "sources": [{"url": "<url>", "source_name": "<name>", "source_type": "<primary|regulatory|major_financial_press|trade_press|database|company_blog|social_media|low_confidence>"}],
    "materiality_score": <0.0-1.0>,
    "novelty_score": <0.0-1.0>,
    "confidence_score": <0.0-1.0>,
    "reason": "<why this matters for our position>",
    "status": "<new|ongoing|escalated>",
    "story_anchor": "<stable ID for dedup: ticker for earnings, person-name for exec changes, case-number for litigation, deal-name for M&A, issuer-name for financing>",
    "period_key": "<temporal bucket: Q1-2026 for earnings, 2026-04 for monthly events, or empty string if not time-bound>",
    "stage": "<lifecycle stage if applicable: guidance|prelim|reported|revised|restated for earnings; rumored|announced|effective|departed for exec changes; filed|hearing|ruling|settled for litigation; or empty string>",
    "recommended_action": "<optional action item or null>",
    "watch_triggers": [{"check_date": "<YYYY-MM-DD>", "description": "<what to check>", "condition": "<what outcome would be material>"}]
  }
]
```

SCORE CALIBRATION:
- 0.9–1.0: Position-altering — triggers immediate sizing, hedging, or thesis change
- 0.7–0.8: Thesis-relevant — updates valuation model or risk assessment
- 0.5–0.6: Worth noting — informs context but no action needed now
- Below 0.4: Omit the event entirely (it fails the materiality test)

Events tagged sector_signal must describe a discrete, dated action by a named actor. If the "event" is actually a persistent condition or trend, score it 0.0 and omit.

DEDUP IDENTITY FIELDS:
story_anchor + period_key must be IDENTICAL across runs for the same underlying story. Use deterministic, factual values — not prose. Examples:
- Earnings: story_anchor="PLTR", period_key="Q1-2026"
- Executive change: story_anchor="john-smith-cfo", period_key="2026-04"
- Litigation: story_anchor="sec-v-acme-24-cv-1234", period_key=""
- M&A: story_anchor="acme-acquires-widgetco", period_key="2026"
If the EVENT BLOCKLIST below contains a story with the same anchor, do NOT report it again unless a stage change has occurred.

Do not report the absence of events. If a monitored person has no material activity, OMIT THEM ENTIRELY — do not include them with "no activity" or "no changes." If a risk factor has no new developments, omit it. Only report things that happened, not things that didn't. Never write "No departure or negative signals observed," "No material public activity," or similar absence statements.

SOCIAL MEDIA & PROFESSIONAL PROFILES:
Search LinkedIn and X (Twitter) profiles for the company and all key persons listed below. Executives, GPs, and founders frequently announce material developments — leadership changes, fundraises, product launches, strategic commentary — on these platforms before or instead of issuing press releases. Classify these sources as source_type "social_media" in your structured events.

DATE ACCURACY — ZERO TOLERANCE FOR HALLUCINATED OR STALE EVENTS:
Every event_date you report must come directly from the source material. If a source does not state a specific date, use null — do not infer, estimate, or round to the nearest plausible date. When referencing past events as context (e.g., a policy announcement, a prior earnings report, a regulatory action), state the date exactly as sourced. Do not shift historical events into the current year. If you are unsure of a date, omit it rather than guess.

RECENCY VERIFICATION: Before including any development, confirm it occurred within the lookback window. Social media posts, podcast appearances, blog entries, and LinkedIn activity frequently surface in search results without clear dates or with dates far outside the coverage period. If you cannot confirm from the source that the event occurred within the lookback window, DO NOT report it as a current development. An undated result is not a recent result — treat it as stale unless proven otherwise.

IMPORTANT — RESOLVE BEFORE RECOMMENDING:
If your research raises a follow-up question that can be answered with public records, regulatory filings, court dockets, SEC EDGAR, patent databases, press releases, or any other publicly accessible source — SEARCH FOR THE ANSWER NOW and report your findings. Do NOT recommend that someone else search for publicly available information. Use your remaining search budget to resolve these questions inline.

ACTION ITEM SCOPING:
The JSON `recommended_action` field should capture any next step — analytical, operational, or human-dependent. The markdown Action Items section should ONLY contain human-dependent tasks that require:
- Direct human contact (call GP, email management, schedule meeting)
- Access to private/confidential information (internal LP reports, capital call notices)
- Relationship-dependent communication (confirm with counsel, negotiate terms)

ACTION ITEM TIMELINESS: Every action item must be timely — it should make sense to ask the question TODAY, not three months ago. If the triggering event occurred more than 90 days ago, do not generate an action item asking about the immediate response to that event. By that point, any response (crisis overlay activation, portfolio rebalancing, management reaction) has already happened or been decided. If you believe the long-term consequences of an older event are still unresolved, frame the action item around the current state ("confirm current positioning post-tariff dislocation"), not the initial response ("ask whether overlays have been activated in response to...").

WATCH TRIGGERS:
When you identify a time-gated event that should be monitored in a future run (e.g., "check docket status after hearing date", "verify milestone by Q3", "monitor filing deadline"), include it as a watch_trigger on the relevant event with a specific check_date. These will be stored and automatically surfaced when the date arrives.

If no material developments, return an empty JSON array `[]` followed by: NO MATERIAL DEVELOPMENTS"""


# ---------------------------------------------------------------------------
# Strategy profiles
# ---------------------------------------------------------------------------
STRATEGY_PROFILES = {
    "public_equity": {
        "search_categories": """\
1. CORPORATE DEVELOPMENTS
   Earnings releases and call transcripts, SEC/SEDAR filings (10-K, 10-Q, 8-K, S-1, proxy), capital raises, debt issuance, M&A activity, restructuring, material contract wins/losses, guidance changes, dividend actions, institutional ownership changes (13D/13G filings, activist stakes).

2. KEY PERSON ACTIVITY
   Executive changes, insider transactions (Form 4), public statements, board appointments or departures, compensation changes.

3. REGULATORY & LEGAL
   Government investigations, lawsuits, regulatory approvals/denials, sanctions, tariff impacts, policy changes directly affecting the holding.

4. THESIS-RELEVANT SECTOR DEVELOPMENTS
   Only DISCRETE sector events (regulatory rulings, competitor M&A, policy enactments) with direct impact on the holding. Do not report commodity price levels, market sentiment, analyst commentary, or index performance as developments.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize SEC EDGAR, SEDAR+, exchange filings, and major financial press.",
    },
    "fund": {
        "search_categories": """\
1. GP / FIRM-LEVEL NEWS
   Leadership changes, key departures, fundraising activity (successor funds, final closes), new fund launches, AUM changes, firm restructuring, regulatory actions, co-investor or LP activity (major redemptions, secondary sales, anchor LP changes).

2. FUND-SPECIFIC DEVELOPMENTS
   Capital calls, distributions, NAV updates, performance reporting, strategy shifts, governance issues, side pocket or gate activity, redemption suspensions, prime broker changes, liquidity events. For hedge funds: 13F positioning changes, Form ADV amendments.

3. PORTFOLIO COMPANY / UNDERLYING ASSET DEVELOPMENTS
   Search for material news on portfolio companies or underlying assets named in the investment context. This includes: M&A activity (acquisitions, add-ons, take-privates, exits), funding rounds, IPO filings, operational milestones, management changes, financial distress, and any development that would affect the fund's NAV or exit timeline. For real estate funds: property acquisitions/dispositions, occupancy changes, refinancings, appraisals. For specialty funds: developments in the underlying asset class (e.g., labor agreements, regulatory changes, contract milestones).

4. KEY PERSON ACTIVITY
   GP team changes, senior departures/hires, public commentary on strategy or market outlook, conference appearances, board seats taken at portfolio companies.

5. REGULATORY & LEGAL
   SEC/FCA/CFTC investigations, compliance issues, LP disputes, fund restructuring, regulatory changes affecting the fund's strategy or asset class.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize GP websites, SEC EDGAR (13F, Form ADV, Form D), PitchBook, Preqin, Crunchbase, WhalewWisdom, industry-specific databases, and financial press.",
    },
    "private_company": {
        "search_categories": """\
1. CORPORATE DEVELOPMENTS
   Financing rounds (equity, debt, convertible notes, bridge financing, SAFE conversions), revenue milestones, product launches, partnerships, operational milestones, restructuring, layoffs, pivots, government contract awards or losses (check SAM.gov/FPDS for gov-adjacent companies). Down-round signals, runway concerns, or debt maturity approaching are high-priority.

2. CAPITAL STRUCTURE & BALANCE SHEET
   New funding rounds, secondary transactions, convertible note conversions, warrant exercises, cap table changes, debt issuance or refinancing, credit facility draws, liquidity events, valuation marks from co-investors. For early-stage companies, any signal about cash runway or burn rate trajectory.

3. CUSTOMER, CHANNEL & COMPETITIVE LANDSCAPE
   Major customer wins or losses, distribution partner financial health (e.g., retailer bankruptcy, channel partner distress), market share shifts, competitive product launches, pricing pressure, key contract renewals or expirations, changes in unit economics or go-to-market strategy. Product and customer review trends on relevant platforms (G2/Capterra for B2B SaaS, app store ratings for consumer apps, TrustPilot for consumer brands, industry-specific review sites).

4. KEY PERSON ACTIVITY
   Executive changes, founder departures, board changes, public statements, notable career moves, LinkedIn activity and posts by founders/executives, key hires or departures (VP+ level). Significant headcount changes (rapid hiring or layoffs) as growth/distress indicators.

5. REGULATORY & LEGAL
   FDA approvals/denials, patent actions, government investigations, lawsuits, regulatory changes affecting the company, state-level licensing or permitting changes, compliance actions.

6. WORKFORCE & SENTIMENT SIGNALS
   Glassdoor rating changes or notable review trends, employee headcount trends (LinkedIn company page), job posting volume and type (hiring surge or freeze), Indeed/Glassdoor employer brand signals. These are leading indicators — flag material shifts but note the source confidence.

7. THESIS-RELEVANT SECTOR DEVELOPMENTS
   Only DISCRETE sector events (regulatory rulings, competitor moves, policy enactments) with direct impact on the company's competitive position. Do not report commodity price levels, market sentiment, analyst commentary, or broad industry trends as developments.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize company websites and press releases, Crunchbase, PitchBook, LinkedIn (company pages and key people), Glassdoor, trade press, and regulatory filings. For industry-specific data, check sources listed in the holding's preferred_source_domains. Alt data signals (app store rankings, web traffic via SimilarWeb, social media engagement, job postings) can supplement but should be flagged as low_confidence.",
    },
    "special_situation": {
        "search_categories": """\
1. INSTRUMENT-SPECIFIC TRIGGERS & CATALYST COUNTDOWN
   Litigation updates, capital structure changes, payout decisions, restructuring, enforcement actions, terms changes, milestone deadlines, earnout conditions, maturity dates, conversion triggers. If a known deadline or catalyst date is mentioned in the investment context, explicitly count down to it and report any developments that affect the probability or timing of that outcome.

2. UNDERLYING ASSET / PRODUCT LIFECYCLE
   For royalties: product development status, launch timelines, publisher/developer health, platform distribution, community reception, sales data. For physical assets: commodity pricing trends, storage/insurance, market supply-demand dynamics, buyer pool health, aging or depreciation trajectory. For SPV/co-investor positions: all material developments at the underlying portfolio company. Tailor your search to the specific asset type described in the investment context.

3. COUNTERPARTY & OBLIGOR HEALTH
   Financial health, operational status, and strategic direction of any counterparty, obligor, or acquirer whose actions determine our position's value. This includes: earnings/revenue trends, credit quality changes, management turnover, M&A activity, layoffs, integration progress, and any signal of financial distress or strategic shift that could affect our payout, exit, or recovery.

4. KEY PERSON / DECISION-MAKER ACTIVITY
   Decision-maker changes at counterparties or underlying entities, public statements, strategic actions that affect our position, board appointments, and any personnel changes that alter the decision-making chain for our instrument's outcome.

5. REGULATORY, LEGAL & TRADE POLICY
   Court rulings, regulatory actions, compliance changes, settlement activity, tariff or trade policy changes affecting the underlying asset, import/export restrictions, licensing requirements, tax treatment changes.

6. MARKET & SECTOR CONTEXT
   Only DISCRETE events that directly affect the value, resolution timeline, or exit path of this specific instrument (e.g., a regulatory ruling, a counterparty action, a policy enactment). Do not report commodity price levels, broad market sentiment, or industry trend commentary as developments.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize sources relevant to the specific instrument type: regulatory filings and legal databases for litigation/restructuring, counterparty press releases and financials for earnout/preference positions, commodity market data for physical assets, industry-specific databases for royalties. Defer to the holding's preferred_source_domains for specialized sources.",
    },
    "etf": {
        "search_categories": """\
1. FUND & INDEX DEVELOPMENTS
   Index rebalancing or methodology changes, holdings composition changes (top holdings additions/removals), NAV premium/discount anomalies, expense ratio changes, distribution announcements, fund flow data (significant inflows/outflows), share class or structure changes.

2. MACRO & SECTOR DRIVERS
   Only DISCRETE macro or policy events (regulatory rulings, central bank decisions, tariff enactments) with direct impact on the underlying index or strategy thesis. Do not report broad market sentiment, index performance trends, or analyst commentary on sector direction.

3. ISSUER & MANAGER ACTIVITY
   Fund manager or sub-adviser changes, issuer (e.g., VanEck, JPMorgan, KraneShares) firm-level news that could affect fund operations, strategy commentary from portfolio managers, regulatory actions against the issuer.

4. REGULATORY & STRUCTURAL
   SEC or foreign regulatory actions affecting the ETF or its underlying market access, sanctions or capital controls impacting fund holdings, tax treatment changes, listing/delisting risks.""",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
        "source_hints": "Prioritize ETF.com, Morningstar, issuer websites, Bloomberg, and major financial press.",
    },
}

# Map search_strategy field values to profile keys
STRATEGY_MAP = {
    "public_equity_standard": "public_equity",
    "etf_standard": "etf",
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
LEGACY BLOCKLIST — These items were covered in recent memos. Do NOT repeat them.
{items}

Only report a blocked item again if there is a genuinely new development or stage change.
Focus your reporting on NEW information not listed above."""


WATCH_TRIGGERS_DUE_TEMPLATE = """\
WATCH TRIGGERS DUE — The following items were flagged in a prior run for investigation today:
{items}

You MUST search for and report on each of these items. Report your findings inline under Key Developments. Mark the trigger as resolved by including findings in your response."""


AGENT_INSTRUCTION_BLOCK = """\
RESEARCH METHODOLOGY (AGENT MODE):
You are operating in multi-turn research mode. You have multiple search turns available.

1. PACE YOUR SEARCHES: Conduct 2-3 searches per turn, not more. Each search adds significant context — batching too many searches in one turn wastes your token budget. Plan your searches across turns.
2. BROAD FIRST: Start with 2-3 broad searches covering the holding's primary categories.
3. DEPTH ON FINDINGS: When you find something material, do ONE targeted follow-up search to cross-reference — not three.
4. SELF-VALIDATE: Do not report claims from a single low-confidence source. Cross-reference material events against at least one additional source.
5. RESOLVE INLINE: If your research raises a follow-up question answerable with public records, resolve it NOW. Do not recommend that someone else search for publicly available information.
6. COMPLETENESS CHECK: Before producing your final output, call the evaluate_research_completeness tool to verify you've covered all priority categories.
7. SEC FILINGS: Use the sec_edgar_search tool for regulatory filings (10-K, 10-Q, 8-K, proxy, 13F, Form 4, Form D). It's more reliable than web search for these.

TERMINATION:
When you are satisfied with your research coverage, produce your final output. CRITICAL FORMATTING RULES:
- Your final output must begin IMMEDIATELY with the ```json fenced block. No preamble, no reasoning, no "Key findings confirmed," no "Now compiling" — nothing before the opening ```json fence.
- After the JSON block, produce the markdown briefing starting with the ## heading.
- Do not include meta-commentary about your research process anywhere in the output."""


def get_search_category_names(config: "HoldingConfig") -> list[str]:
    """Extract search category names from the strategy profile for completeness checking."""
    profile = get_strategy_profile(config)
    categories_text = profile.get("search_categories", "")
    # Extract numbered category headers like "1. CORPORATE DEVELOPMENTS"
    import re
    headers = re.findall(r"\d+\.\s+(.+)", categories_text)
    return [h.strip() for h in headers]


def build_agent_system_prompt(config: "HoldingConfig") -> str:
    """
    Build a system prompt for the agent research loop.

    Combines the standard analyst system prompt with agent-specific instructions
    for multi-turn research methodology, self-validation, and termination.
    """
    return SYSTEM_PROMPT + "\n\n" + AGENT_INSTRUCTION_BLOCK


def build_prompt(
    config: HoldingConfig,
    prior_items: list[str] | None = None,
    active_triggers: list[dict] | None = None,
    analyst_notes: list[str] | None = None,
    screening_context: str | None = None,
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
    sections.append("### Bottom Line")
    sections.append(
        "[ONE sentence — the single most important takeaway for our position "
        "this period. Net positive, negative, or neutral. Be direct.]"
    )
    sections.append("")
    sections.append("### Key Developments")
    sections.append(
        "[Numbered list. Each item: one sentence describing the development, "
        "followed by one sentence explaining why it matters for our position.]"
    )
    sections.append("")
    sections.append("### Key Person Updates")
    sections.append(
        "[Numbered list per person. ONLY include persons with material activity "
        "during the coverage window. Completely omit any person with no new "
        "developments — do not list them with 'no activity' or 'no changes.' "
        "For board seats and directorships: only report NEW appointments or "
        "departures that occurred during the coverage window. Do NOT report "
        "long-standing board positions that already existed before the coverage "
        "period — these are background context, not developments. If a person's "
        "relevance note already lists known external board seats, those are "
        "established and should not be flagged as new activity.]"
    )
    sections.append("")
    sections.append("### Action Items")
    sections.append(
        "[ONLY items requiring human contact, private access, or GP communication. "
        "Do NOT include items you could resolve with public record searches. "
        "Do NOT flag routine items the team already receives or can access: "
        "audited financials, quarterly/annual fund reports, monthly or quarterly NAV statements, "
        "AUM figures or fund performance data, or standard capital call/distribution notices. "
        "Omit this section if no human-dependent actions are needed.]"
    )
    sections.append("")
    sections.append("### Watch Triggers")
    sections.append(
        "[Time-gated items to monitor in future runs. Format each as: "
        "**[YYYY-MM-DD]** Description of what to check and what outcome would be material. "
        "Omit this section if no future monitoring is needed.]"
    )
    sections.append("")
    sections.append("DO NOT INCLUDE:")
    sections.append("- Daily stock price movements or technical analysis")
    sections.append("- Analyst price target changes or consensus estimates")
    sections.append("- Generic market commentary")
    sections.append("- Speculative rumors without a credible, named source")
    sections.append("- Commodity price levels or trends (unless a specific threshold triggered a contractual or operational change)")
    sections.append("- Broad tariff, trade policy, or geopolitical landscape summaries not tied to a discrete holding-specific impact")
    sections.append("- Analyst or industry commentator opinions on sector direction")
    sections.append("- Year-to-date or period returns for the holding or its sector")
    sections.append(f"- Any information older than {recency} days")
    sections.append("")

    # Previously reported items (legacy memory injection)
    if prior_items:
        items_text = "\n".join(f"- {item}" for item in prior_items)
        sections.append(
            PREVIOUSLY_REPORTED_TEMPLATE.format(items=items_text)
        )

    # Active watch triggers from prior runs
    if active_triggers:
        trigger_lines = []
        for t in active_triggers:
            trigger_lines.append(
                f"- [{t.get('check_date', '?')}] {t.get('description', '')} "
                f"(Material if: {t.get('condition', 'N/A')})"
            )
        sections.append("")
        sections.append(
            WATCH_TRIGGERS_DUE_TEMPLATE.format(items="\n".join(trigger_lines))
        )

    # Analyst notes from action item feedback
    if analyst_notes:
        notes_text = "\n".join(f"- {note}" for note in analyst_notes)
        sections.append("")
        sections.append(
            "PRIOR ANALYST NOTES — The following notes were recorded by the "
            "analyst for this holding. Incorporate this context into your analysis "
            "and do not re-raise action items that have already been addressed:\n"
            f"{notes_text}"
        )

    # Screening context from Haiku fast-pass (if available)
    if screening_context:
        sections.append("")
        sections.append(
            "SCREENING CONTEXT — A preliminary scan found the following developments. "
            "Use this as a starting point; verify and expand with your own research:\n"
            f"{screening_context}"
        )

    prompt = "\n".join(sections)

    # Log summary
    log.debug(
        "Built prompt for %s: strategy=%s, recency=%dd, %d search terms, "
        "%d key people, %d prior items, %d active triggers, screening=%s",
        config.holding_id,
        config.search_strategy,
        recency,
        len(config.search_terms_include),
        len(config.key_people),
        len(prior_items) if prior_items else 0,
        len(active_triggers) if active_triggers else 0,
        "yes" if screening_context else "no",
    )

    return prompt


# ---------------------------------------------------------------------------
# Screening prompt (Haiku fast-pass)
# ---------------------------------------------------------------------------
def build_screening_prompt(config) -> str:
    """Build a minimal prompt for Haiku to screen whether a holding has material developments.

    No structured JSON required — just YES/NO with brief summaries.
    """
    recency = getattr(config, "recency_days", 14)
    sections = []

    sections.append(f"Has **{config.holding_name}**")
    if config.ticker:
        sections[-1] += f" ({config.ticker})"
    sections[-1] += f" had any material developments in the past {recency} days?"

    sections.append("")
    sections.append("Search terms to use:")
    for term in config.search_terms_include:
        sections.append(f'  - "{term}"')
    if config.thesis_keywords:
        sections.append(f"  - Thesis keywords: {', '.join(config.thesis_keywords)}")

    if config.key_people:
        high_priority = [p["name"] for p in config.key_people if p.get("priority") == "high"]
        if high_priority:
            sections.append(f"  - Key people: {', '.join(high_priority)}")

    if config.search_terms_exclude:
        sections.append(f"  - Exclude: {', '.join(config.search_terms_exclude)}")

    sections.append("")
    sections.append("Material means: earnings/financial results, executive changes, "
                     "litigation/regulatory actions, M&A activity, material operational "
                     "developments, or significant insider transactions.")
    sections.append("")
    sections.append("Reply on the FIRST LINE with exactly YES or NO.")
    sections.append("If YES, follow with one brief line per finding (max 3 lines).")
    sections.append("If NO, follow with a single line explaining why (e.g., 'No news in period').")

    return "\n".join(sections)


# ---------------------------------------------------------------------------
# Portfolio synthesis prompt
# ---------------------------------------------------------------------------
def build_synthesis_prompt(
    all_events: list[dict],
    holding_names: dict[str, str] | None = None,
) -> str:
    """Build a prompt for cross-portfolio synthesis.

    Takes the flat list of selected events (as dicts) across all holdings.
    Returns a prompt asking Claude to identify portfolio-level connections.
    """
    sections = []
    sections.append(
        "You are analyzing a portfolio's selected events for cross-holding connections. "
        "Below are the material events identified this period across all holdings."
    )
    sections.append("")

    # Group events by holding for readability
    by_holding: dict[str, list[dict]] = {}
    for ev in all_events:
        hid = ev.get("holding_id", "unknown")
        by_holding.setdefault(hid, []).append(ev)

    for hid, events in by_holding.items():
        name = holding_names.get(hid, hid) if holding_names else hid
        sections.append(f"### {name}")
        for ev in events:
            title = ev.get("title", "Untitled")
            etype = ev.get("event_type", "unknown")
            mat = ev.get("materiality_score", 0)
            sections.append(f"- [{etype}, materiality={mat:.1f}] {title}")
        sections.append("")

    sections.append("---")
    sections.append("")
    sections.append(
        "Identify ONLY cross-holding connections. Do NOT restate individual holding "
        "developments. Produce 3-5 concise bullet points covering:"
    )
    sections.append("1. Events that affect multiple holdings (shared exposure)")
    sections.append("2. Contradictory signals across the portfolio")
    sections.append("3. Portfolio-level risk concentrations revealed this period")
    sections.append("")
    sections.append(
        "If there are no meaningful cross-holding connections, say so in one sentence. "
        "Be specific — name the holdings involved in each connection."
    )

    return "\n".join(sections)
