"""
Query builder — assembles prompts from HoldingConfig fields using
strategy-specific profiles.

Each search strategy (public_equity, fund, private_company, special_situation)
produces a different prompt structure emphasizing different event types,
recency windows, and source hints.
"""

import logging
from datetime import datetime

from config_loader import HoldingConfig
from prompt_loader import load_prompt, load_strategy

log = logging.getLogger(__name__)


def _today_anchor() -> str:
    """Return a dated anchor line injected at the top of every prompt.

    The model has no reliable internal clock and will anchor on its training
    prior ("today is April 2025") unless the current date is given explicitly
    in the prompt. Including both ISO and human-readable forms is redundant
    but cheap insurance against hallucinated dates.
    """
    now = datetime.now()
    return (
        f"TODAY: {now.strftime('%Y-%m-%d')} "
        f"({now.strftime('%A, %B %d, %Y')}). "
        "Every date in your output must either come from a cited source or "
        "match TODAY exactly. Do NOT state any other date as 'today' or "
        "'current'. If a source is dated before TODAY, treat it as historical."
    )

# ---------------------------------------------------------------------------
# System prompt and strategy profiles (loaded from prompts/ directory)
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = load_prompt("system_prompt")

STRATEGY_PROFILES = {
    name: load_strategy(name)
    for name in ("public_equity", "fund", "private_company", "special_situation", "etf")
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


PREVIOUSLY_REPORTED_TEMPLATE = load_prompt("previously_reported")
WATCH_TRIGGERS_DUE_TEMPLATE = load_prompt("watch_triggers_due")
AGENT_INSTRUCTION_BLOCK = load_prompt("agent_instructions")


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

    # Date anchor first — guards against model drift to training-cutoff dates
    sections.append(_today_anchor())
    sections.append("")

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

    sections.append(_today_anchor())
    sections.append("")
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
    sections.append(load_prompt("screening"))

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
    # Build the events block that gets injected into the template
    lines = []
    by_holding: dict[str, list[dict]] = {}
    for ev in all_events:
        hid = ev.get("holding_id", "unknown")
        by_holding.setdefault(hid, []).append(ev)

    for hid, events in by_holding.items():
        name = holding_names.get(hid, hid) if holding_names else hid
        lines.append(f"### {name}")
        for ev in events:
            title = ev.get("title", "Untitled")
            etype = ev.get("event_type", "unknown")
            mat = ev.get("materiality_score", 0)
            lines.append(f"- [{etype}, materiality={mat:.1f}] {title}")
        lines.append("")

    events_block = "\n".join(lines)
    return load_prompt("synthesis").format(events_block=events_block)
