"""
Portfolio config loader — parses portfolio_combined.json into typed HoldingConfig
objects that actively drive the pipeline.

Validates, normalizes, and produces one HoldingConfig per holding. The rest of the
pipeline operates on HoldingConfig objects, not raw dicts.
"""

import json
import logging
import os
import sys
from dataclasses import dataclass, field

from schema_validation import (
    validate_portfolio_config,
    normalize_portfolio,
)

log = logging.getLogger(__name__)

# Organization name — used in memo headers, footers, and email templates.
# Set via ORG_NAME environment variable or defaults to "Your Organization".
ORG_NAME = os.environ.get("ORG_NAME", "Your Organization")

# Display order for asset types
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

PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}


# ---------------------------------------------------------------------------
# HoldingConfig dataclass
# ---------------------------------------------------------------------------
@dataclass
class HoldingConfig:
    """Parsed, typed representation of a single portfolio holding."""

    # Identity
    holding_id: str
    holding_name: str
    display_name: str
    asset_type: str
    subtype: str
    status: str
    priority_tier: str

    # Identifiers
    ticker: str
    ticker_display: str  # "EQX" or "Private"

    # Descriptive
    aliases: list[str]
    description_one_line: str

    # Investment context
    thesis_summary: str
    why_we_own_it: str
    key_debate: str
    risk_tags: list[str]
    thesis_keywords: list[str]

    # Monitoring profile
    priority_event_types: list[str]
    secondary_event_types: list[str]
    recency_days: int
    memory_days: int

    # Key people
    key_people: list[dict] = field(default_factory=list)

    # Search config
    search_terms_include: list[str] = field(default_factory=list)
    search_terms_exclude: list[str] = field(default_factory=list)
    disambiguation_terms: list[str] = field(default_factory=list)
    preferred_source_domains: list[str] = field(default_factory=list)
    search_strategy: str = "special_situation_standard"

    # Workflow config
    enable_web_search: bool = True
    enable_person_monitoring: bool = True
    enable_sector_context: bool = False
    emit_executive_summary: bool = True
    emit_team_memo: bool = True
    include_in_weekly_run: bool = True

    # Fund family (for sibling-fund dedup)
    fund_family: str = ""
    fund_family_primary: bool = False

    # Notes
    notes: dict = field(default_factory=dict)

    # Raw holding dict for backward compatibility
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def asset_type_label(self) -> str:
        return ASSET_TYPE_LABELS.get(self.asset_type, self.asset_type)


# ---------------------------------------------------------------------------
# Extraction helpers
# ---------------------------------------------------------------------------
def _extract_ticker(identifiers: dict) -> str:
    """Extract ticker string from identifiers dict."""
    ticker = identifiers.get("ticker", "")
    if isinstance(ticker, dict):
        # Handle tickers dict with exchange keys (e.g., {"TSX": "EQX", "NYSE": "EQX"})
        values = list(ticker.values())
        return values[0] if values else ""
    return ticker or ""


def _ticker_display(ticker: str) -> str:
    return ticker if ticker else "Private"


# ---------------------------------------------------------------------------
# HoldingConfig builder
# ---------------------------------------------------------------------------
def holding_to_config(holding: dict) -> HoldingConfig:
    """Convert a raw holding dict into a HoldingConfig object."""
    identifiers = holding.get("identifiers", {})
    ticker = _extract_ticker(identifiers)

    ic = holding.get("investment_context", {})
    if isinstance(ic, str):
        # Backward compat: plain string investment context
        ic = {"thesis_summary": ic}

    mp = holding.get("monitoring_profile", {})
    sc = holding.get("search_config", {})
    wc = holding.get("workflow_config", {})

    return HoldingConfig(
        holding_id=holding.get("holding_id", ""),
        holding_name=holding.get("holding_name", ""),
        display_name=holding.get("display_name", holding.get("holding_name", "")),
        asset_type=holding.get("asset_type", "other"),
        subtype=holding.get("subtype", ""),
        status=holding.get("status", "active"),
        priority_tier=holding.get("priority_tier", "medium"),
        ticker=ticker,
        ticker_display=_ticker_display(ticker),
        aliases=holding.get("aliases", []),
        description_one_line=holding.get("description", {}).get("one_line", ""),
        thesis_summary=ic.get("thesis_summary", ""),
        why_we_own_it=ic.get("why_we_own_it", ""),
        key_debate=ic.get("key_debate", ""),
        risk_tags=ic.get("risk_tags", []),
        thesis_keywords=ic.get("thesis_keywords", []),
        priority_event_types=mp.get("priority_event_types", []),
        secondary_event_types=mp.get("secondary_event_types", []),
        recency_days=mp.get("recency_days", 14),
        memory_days=mp.get("memory_days", 30),
        key_people=holding.get("key_people", []),
        search_terms_include=sc.get("search_terms_include", []),
        search_terms_exclude=sc.get("search_terms_exclude", []),
        disambiguation_terms=sc.get("disambiguation_terms", []),
        preferred_source_domains=sc.get("preferred_source_domains", []),
        search_strategy=sc.get("search_strategy", "special_situation_standard"),
        enable_web_search=wc.get("enable_web_search", True),
        enable_person_monitoring=wc.get("enable_person_monitoring", True),
        enable_sector_context=wc.get("enable_sector_context", False),
        emit_executive_summary=wc.get("emit_executive_summary", True),
        emit_team_memo=wc.get("emit_team_memo", True),
        include_in_weekly_run=wc.get("include_in_weekly_run", True),
        fund_family=holding.get("fund_family", ""),
        fund_family_primary=holding.get("fund_family_primary", False),
        notes=holding.get("notes", {}),
        raw=holding,
    )


# ---------------------------------------------------------------------------
# Portfolio loader
# ---------------------------------------------------------------------------
def load_portfolio(
    path: str,
    skip_validation: bool = False,
) -> tuple[dict, list[HoldingConfig]]:
    """
    Load portfolio_combined.json, validate, normalize, and return typed configs.

    Returns:
        (raw_portfolio_dict, list_of_active_HoldingConfig_objects)

    Exits with error if validation fails (unless skip_validation=True).
    """
    with open(path, "r", encoding="utf-8") as f:
        portfolio = json.load(f)

    # Validate
    if not skip_validation:
        errors = validate_portfolio_config(portfolio)
        if errors:
            log.error("Portfolio validation failed with %d error(s):", len(errors))
            for err in errors:
                log.error("  %s", err)
            sys.exit(1)
        log.info("Portfolio validation passed.")

    # Normalize
    normalize_portfolio(portfolio)

    # Convert to HoldingConfig objects
    configs = []
    for holding in portfolio.get("holdings", []):
        config = holding_to_config(holding)
        # Filter: only active holdings included in weekly run
        if config.status == "active" and config.include_in_weekly_run:
            configs.append(config)

    log.info(
        "Loaded %d active holdings from %d total (schema v%s).",
        len(configs),
        len(portfolio.get("holdings", [])),
        portfolio.get("version", "unknown"),
    )

    return portfolio, configs


def flatten_by_asset_type(configs: list[HoldingConfig]) -> list[HoldingConfig]:
    """Sort configs by asset_type display order, then by priority_tier (high first)."""
    type_rank = {t: i for i, t in enumerate(ASSET_TYPE_ORDER)}
    return sorted(
        configs,
        key=lambda c: (
            type_rank.get(c.asset_type, 99),
            PRIORITY_RANK.get(c.priority_tier, 99),
        ),
    )


def find_holdings(
    configs: list[HoldingConfig], query: str
) -> list[HoldingConfig]:
    """Find holdings matching a search query (name, id, alias)."""
    query_lower = query.lower()
    matches = []
    for c in configs:
        searchable = [c.holding_name, c.display_name, c.holding_id] + c.aliases
        if any(query_lower in s.lower() for s in searchable):
            matches.append(c)
    return matches
