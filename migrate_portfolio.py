#!/usr/bin/env python3
"""
Migration script: portfolio_combined.json v1 → v2

Reads the current flat-category portfolio file, enriches each holding
via Claude Haiku, and writes the new v2 schema.

Usage:
    python migrate_portfolio.py                  # full migration
    python migrate_portfolio.py --dry-run        # preview without writing
    python migrate_portfolio.py --skip-enrich    # structural migration only, no API calls
"""

import argparse
import json
import os
import re
import sys
import time

import anthropic
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(SCRIPT_DIR, ".env"), override=True)
INPUT_FILE = os.path.join(SCRIPT_DIR, "portfolio_combined.json")
OUTPUT_FILE = os.path.join(SCRIPT_DIR, "portfolio_combined_v2.json")

MODEL = "claude-haiku-4-5-20251001"
INTER_CALL_DELAY = 1  # seconds between API calls


# ---------------------------------------------------------------------------
# Taxonomy & defaults
# ---------------------------------------------------------------------------
TAXONOMY = {
    "asset_types": [
        "public_equity",
        "evergreen_fund",
        "drawdown_fund",
        "direct_investment",
        "special_situation",
        "other",
    ],
    "event_types": [
        "earnings",
        "sec_filing",
        "insider_transaction",
        "executive_change",
        "board_change",
        "m_and_a",
        "financing",
        "regulatory_action",
        "litigation",
        "operational_update",
        "capital_structure",
        "fundraising",
        "personnel_turnover",
        "strategy_shift",
        "valuation_mark",
        "distribution",
        "capital_call",
        "governance_issue",
        "sector_signal",
        "other",
    ],
    "source_types": [
        "primary",
        "regulatory",
        "major_financial_press",
        "trade_press",
        "company_blog",
        "database",
        "low_confidence",
    ],
}

GLOBAL_DEFAULTS = {
    "memory_days_default": 30,
    "default_search_recency_days": 14,
    "default_max_searches": 5,
}

# Map (category, holding_type) → asset_type
ASSET_TYPE_MAP = {
    ("Public Equities", "public_equity"): "public_equity",
    ("Public Equities", "fund"): "public_equity",  # ETFs like GDX, JEPI, KWEB
    ("Evergreen Funds", "fund"): "evergreen_fund",
    ("Drawdown Funds", "fund"): "drawdown_fund",
    ("Direct Investments (Part 1)", "private_equity"): "direct_investment",
    ("Direct Investments (Part 2)", "private_equity"): "direct_investment",
    ("Direct Investments (Part 2)", "other"): "special_situation",
    ("Miscellaneous & Special Situations", "other"): "special_situation",
    ("Miscellaneous & Special Situations", "fund"): "drawdown_fund",
    ("Miscellaneous & Special Situations", "real_asset"): "special_situation",
}

# Default monitoring profiles by asset type
DEFAULT_MONITORING = {
    "public_equity": {
        "priority_event_types": [
            "earnings", "sec_filing", "insider_transaction",
            "executive_change", "regulatory_action", "operational_update",
        ],
        "secondary_event_types": ["m_and_a", "litigation", "sector_signal"],
        "recency_days": 14,
        "memory_days": 30,
    },
    "evergreen_fund": {
        "priority_event_types": [
            "personnel_turnover", "strategy_shift", "fundraising",
            "governance_issue", "operational_update",
        ],
        "secondary_event_types": ["sector_signal", "regulatory_action"],
        "recency_days": 21,
        "memory_days": 45,
    },
    "drawdown_fund": {
        "priority_event_types": [
            "fundraising", "capital_call", "distribution",
            "personnel_turnover", "strategy_shift", "governance_issue",
        ],
        "secondary_event_types": ["valuation_mark", "sector_signal"],
        "recency_days": 30,
        "memory_days": 60,
    },
    "direct_investment": {
        "priority_event_types": [
            "financing", "executive_change", "m_and_a",
            "operational_update", "regulatory_action",
        ],
        "secondary_event_types": ["litigation", "sector_signal", "strategy_shift"],
        "recency_days": 14,
        "memory_days": 30,
    },
    "special_situation": {
        "priority_event_types": [
            "litigation", "regulatory_action", "financing",
            "capital_structure", "operational_update",
        ],
        "secondary_event_types": ["m_and_a", "executive_change", "sector_signal"],
        "recency_days": 14,
        "memory_days": 30,
    },
    "other": {
        "priority_event_types": ["operational_update", "regulatory_action"],
        "secondary_event_types": ["sector_signal"],
        "recency_days": 14,
        "memory_days": 30,
    },
}

# Default workflow config by asset type
DEFAULT_WORKFLOW = {
    "public_equity": {
        "enable_web_search": True,
        "enable_person_monitoring": True,
        "enable_sector_context": True,
        "emit_executive_summary": True,
        "emit_team_memo": True,
        "include_in_weekly_run": True,
    },
    "evergreen_fund": {
        "enable_web_search": True,
        "enable_person_monitoring": True,
        "enable_sector_context": False,
        "emit_executive_summary": True,
        "emit_team_memo": True,
        "include_in_weekly_run": True,
    },
    "drawdown_fund": {
        "enable_web_search": True,
        "enable_person_monitoring": True,
        "enable_sector_context": False,
        "emit_executive_summary": True,
        "emit_team_memo": True,
        "include_in_weekly_run": True,
    },
    "direct_investment": {
        "enable_web_search": True,
        "enable_person_monitoring": True,
        "enable_sector_context": True,
        "emit_executive_summary": True,
        "emit_team_memo": True,
        "include_in_weekly_run": True,
    },
    "special_situation": {
        "enable_web_search": True,
        "enable_person_monitoring": True,
        "enable_sector_context": False,
        "emit_executive_summary": True,
        "emit_team_memo": True,
        "include_in_weekly_run": True,
    },
    "other": {
        "enable_web_search": True,
        "enable_person_monitoring": False,
        "enable_sector_context": False,
        "emit_executive_summary": False,
        "emit_team_memo": True,
        "include_in_weekly_run": True,
    },
}

# Default search exclude terms
DEFAULT_SEARCH_EXCLUDE = [
    "reddit",
    "stocktwits",
    "price target roundup",
    "job posting",
    "sponsored content",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def slugify(name: str) -> str:
    """Convert a holding name to a stable machine-readable ID."""
    s = name.lower()
    # Remove common suffixes
    for suffix in [", inc.", ", l.p.", ", llc", " inc.", " l.p.", " llc", " corp.", " ltd."]:
        s = s.replace(suffix, "")
    # Remove parenthetical content
    s = re.sub(r"\s*\(.*?\)", "", s)
    # Replace non-alphanumeric with underscores
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = s.strip("_")
    # Collapse multiple underscores
    s = re.sub(r"_+", "_", s)
    return s


def infer_exchange(ticker: str, context: str) -> str:
    """Try to infer stock exchange from context."""
    if not ticker:
        return ""
    ctx_lower = context.lower() if context else ""
    if "nyse" in ctx_lower or f"NYSE:{ticker}" in context:
        return "NYSE"
    if "nasdaq" in ctx_lower:
        return "NASDAQ"
    if "tsx" in ctx_lower:
        return "TSX"
    # Default guesses for known tickers
    nyse_tickers = {"EQX", "IAG", "GDX", "JEPI", "KWEB", "TTWO", "TM", "VOYG"}
    nasdaq_tickers = {"CELC"}
    if ticker in nyse_tickers:
        return "NYSE"
    if ticker in nasdaq_tickers:
        return "NASDAQ"
    return ""


def build_aliases(holding_name: str, ticker: str | None, display_name: str) -> list[str]:
    """Generate common aliases for a holding."""
    aliases = set()
    aliases.add(holding_name)
    if display_name and display_name != holding_name:
        aliases.add(display_name)
    if ticker:
        aliases.add(ticker)
    # Add name without suffixes
    for suffix in [" Inc.", " Corp.", " L.P.", " LLC", " Ltd."]:
        if holding_name.endswith(suffix):
            aliases.add(holding_name[:-len(suffix)])
    return sorted(aliases)


def infer_display_name(holding_name: str) -> str:
    """Create a short display name from the full holding name."""
    name = holding_name
    for suffix in [", Inc.", " Inc.", ", L.P.", " L.P.", ", LLC", " LLC",
                   " Corp.", " Ltd.", " (US)", " (Delaware) LP"]:
        name = name.replace(suffix, "")
    # Remove parenthetical at end
    name = re.sub(r"\s*\(.*?\)\s*$", "", name)
    return name.strip()


def migrate_key_persons(persons: list[dict], holding_id: str) -> list[dict]:
    """Convert key_persons to key_people with new fields."""
    result = []
    for i, p in enumerate(persons):
        name = p.get("name", "")
        title = p.get("title", "")
        relevance = p.get("relevance", "")

        # Skip placeholder entries
        if name.startswith("[") and "to be confirmed" in name.lower():
            continue

        # Generate person_id
        name_slug = slugify(name)
        person_id = f"{holding_id}_{name_slug}" if name_slug else f"{holding_id}_person_{i}"

        # Infer priority from title
        priority = "medium"
        high_titles = ["ceo", "cio", "founder", "managing partner", "chairman",
                       "president", "portfolio manager", "general partner"]
        title_lower = title.lower()
        if any(t in title_lower for t in high_titles):
            priority = "high"

        # Infer monitor_for from title and relevance
        monitor_for = ["departure", "appointment"]
        rel_lower = relevance.lower()
        if "insider" in rel_lower or "form 4" in rel_lower:
            monitor_for.append("insider_transaction")
        if "public" in rel_lower or "comment" in rel_lower or "interview" in rel_lower:
            monitor_for.append("public_comments")
        if "compensation" in rel_lower:
            monitor_for.append("compensation")
        if any(x in title_lower for x in ["ceo", "founder", "cio", "managing partner"]):
            if "insider_transaction" not in monitor_for:
                monitor_for.append("insider_transaction")
            if "public_comments" not in monitor_for:
                monitor_for.append("public_comments")

        result.append({
            "person_id": person_id,
            "name": name,
            "title": title,
            "priority": priority,
            "relevance": relevance,
            "monitor_for": monitor_for,
        })
    return result


# ---------------------------------------------------------------------------
# Claude enrichment
# ---------------------------------------------------------------------------
ENRICH_PROMPT = """\
You are a data migration assistant. Given the investment context for a portfolio holding, extract structured fields.

HOLDING: {holding_name}
ASSET TYPE: {asset_type}
CURRENT INVESTMENT CONTEXT:
{investment_context}

Extract the following fields as a JSON object. Be concise — short, sharp sentences. If a field cannot be determined, use an empty string or empty array.

{{
  "one_line": "Single sentence describing what this company/fund/asset is. Max 25 words.",
  "thesis_summary": "1-2 sentence investment thesis. What matters most. Max 50 words.",
  "why_we_own_it": "One sentence on why this is in the portfolio. Max 25 words.",
  "key_debate": "One sentence on the central question or risk. Max 25 words.",
  "risk_tags": ["array", "of", "short", "risk", "tags"],
  "thesis_keywords": ["array", "of", "monitoring", "keywords", "for", "search"],
  "subtype": "One-word or hyphenated subtype (e.g., gold_miner, venture_fund, convertible_note, digital_health, cannabis_brand)",
  "search_terms_exclude": ["false", "positive", "patterns", "to", "exclude"],
  "disambiguation_terms": ["terms", "that", "help", "disambiguate", "from", "similarly", "named", "entities"]
}}

Return ONLY valid JSON, no markdown fences or explanation."""


def enrich_holding(client: anthropic.Anthropic, holding_name: str,
                   asset_type: str, investment_context: str) -> dict:
    """Call Claude to extract structured fields from investment context."""
    prompt = ENRICH_PROMPT.format(
        holding_name=holding_name,
        asset_type=asset_type,
        investment_context=investment_context,
    )

    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        text = ""
        for block in response.content:
            if block.type == "text":
                text += block.text

        # Strip markdown fences if present
        text = text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)

        return json.loads(text)
    except (json.JSONDecodeError, Exception) as e:
        print(f"  WARNING: Enrichment failed for {holding_name}: {e}")
        return {}


# ---------------------------------------------------------------------------
# Core migration
# ---------------------------------------------------------------------------
def migrate_holding(category: str, holding: dict, enriched: dict) -> dict:
    """Transform a v1 holding dict into v2 schema."""
    name = holding["holding_name"]
    ticker = holding.get("ticker") or ""
    holding_type = holding.get("holding_type", "other")
    context = holding.get("investment_context", "")
    persons = holding.get("key_persons", [])
    search_terms = holding.get("search_terms", [])

    # Derive asset_type
    asset_type = ASSET_TYPE_MAP.get((category, holding_type), "other")

    # Build holding_id
    holding_id = slugify(name)

    # Display name
    display_name = infer_display_name(name)

    # Priority tier
    if asset_type == "public_equity":
        priority_tier = "high"
    elif asset_type in ("evergreen_fund", "direct_investment"):
        priority_tier = "medium"
    elif context.startswith("[TO BE POPULATED") or context.startswith("[TO BE REFINED"):
        priority_tier = "low"
    else:
        priority_tier = "medium"

    # Identifiers
    exchange = infer_exchange(ticker, context)
    identifiers = {
        "ticker": ticker,
        "exchange": exchange,
    }

    # Aliases
    aliases = build_aliases(name, ticker, display_name)

    # Description
    one_line = enriched.get("one_line", "")
    description = {"one_line": one_line}

    # Investment context (structured)
    inv_context = {
        "thesis_summary": enriched.get("thesis_summary", context),
        "why_we_own_it": enriched.get("why_we_own_it", ""),
        "key_debate": enriched.get("key_debate", ""),
        "risk_tags": enriched.get("risk_tags", []),
        "thesis_keywords": enriched.get("thesis_keywords", []),
    }

    # Monitoring profile
    monitoring = dict(DEFAULT_MONITORING.get(asset_type, DEFAULT_MONITORING["other"]))

    # Key people
    key_people = migrate_key_persons(persons, holding_id)

    # Search config
    search_config = {
        "search_terms_include": search_terms,
        "search_terms_exclude": enriched.get("search_terms_exclude", DEFAULT_SEARCH_EXCLUDE.copy()),
        "disambiguation_terms": enriched.get("disambiguation_terms", []),
        "preferred_source_types": ["primary", "regulatory", "major_financial_press"],
        "preferred_source_domains": [],
        "blocked_source_domains": [],
        "search_strategy": f"{asset_type}_standard",
    }

    # Add sec.gov for public equities
    if asset_type == "public_equity" and ticker:
        search_config["preferred_source_domains"].append("sec.gov")

    # Workflow config
    workflow = dict(DEFAULT_WORKFLOW.get(asset_type, DEFAULT_WORKFLOW["other"]))

    # Notes
    notes = {}
    structure_note = holding.get("structure_note")
    if structure_note:
        notes["structure_note"] = structure_note
    notes["analyst_notes"] = ""
    notes["known_false_positive_patterns"] = []

    # Build the v2 holding
    v2 = {
        "holding_id": holding_id,
        "holding_name": name,
        "display_name": display_name,
        "asset_type": asset_type,
        "subtype": enriched.get("subtype", ""),
        "status": "active",
        "priority_tier": priority_tier,
        "identifiers": identifiers,
        "aliases": aliases,
        "description": description,
        "investment_context": inv_context,
        "monitoring_profile": monitoring,
        "key_people": key_people,
        "search_config": search_config,
        "workflow_config": workflow,
        "notes": notes,
    }

    # Type-specific extensions
    if asset_type in ("drawdown_fund", "evergreen_fund"):
        gp = holding.get("gp", "")
        fund_structure = holding.get("fund_structure", "")
        if not fund_structure:
            fund_structure = "evergreen" if asset_type == "evergreen_fund" else "drawdown"
        v2["fund_profile"] = {
            "gp": gp,
            "fund_structure": fund_structure,
            "strategy": enriched.get("subtype", ""),
        }

    if asset_type == "special_situation" and structure_note:
        v2["special_situation_profile"] = {
            "instrument_type": enriched.get("subtype", ""),
            "key_terms_to_monitor": enriched.get("thesis_keywords", []),
        }

    return v2


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
CATEGORY_ORDER = [
    "Public Equities",
    "Evergreen Funds",
    "Drawdown Funds",
    "Direct Investments (Part 1)",
    "Direct Investments (Part 2)",
    "Miscellaneous & Special Situations",
]


def main():
    parser = argparse.ArgumentParser(description="Migrate portfolio_combined.json to v2 schema")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    parser.add_argument("--skip-enrich", action="store_true", help="Skip Claude enrichment")
    args = parser.parse_args()

    # Load v1
    print(f"Loading {INPUT_FILE}...")
    with open(INPUT_FILE, "r", encoding="utf-8") as f:
        v1 = json.load(f)

    # Flatten holdings in order
    flat = []
    for cat in CATEGORY_ORDER:
        if cat in v1:
            for h in v1[cat]:
                flat.append((cat, h))
    for cat in v1:
        if cat not in CATEGORY_ORDER:
            for h in v1[cat]:
                flat.append((cat, h))

    print(f"Found {len(flat)} holdings across {len(v1)} categories.")

    # Set up Claude client for enrichment
    client = None
    if not args.skip_enrich:
        client = anthropic.Anthropic()
        print(f"Using {MODEL} for enrichment.")

    # Migrate each holding
    v2_holdings = []
    seen_ids = set()
    for i, (cat, h) in enumerate(flat):
        name = h["holding_name"]
        holding_type = h.get("holding_type", "other")
        asset_type = ASSET_TYPE_MAP.get((cat, holding_type), "other")
        context = h.get("investment_context", "")

        print(f"  [{i+1}/{len(flat)}] {name} ({cat} -> {asset_type})")

        # Enrichment
        enriched = {}
        if client and context and not context.startswith("[TO BE POPULATED"):
            enriched = enrich_holding(client, name, asset_type, context)
            time.sleep(INTER_CALL_DELAY)

        v2_holding = migrate_holding(cat, h, enriched)

        # Deduplicate holding_id
        base_id = v2_holding["holding_id"]
        if base_id in seen_ids:
            suffix = 2
            while f"{base_id}_{suffix}" in seen_ids:
                suffix += 1
            v2_holding["holding_id"] = f"{base_id}_{suffix}"
        seen_ids.add(v2_holding["holding_id"])

        v2_holdings.append(v2_holding)

    # Build v2 document
    v2_doc = {
        "version": "2.0",
        "updated_at": "2026-04-06",
        "global_defaults": GLOBAL_DEFAULTS,
        "taxonomy": TAXONOMY,
        "holdings": v2_holdings,
    }

    # Summary
    type_counts = {}
    for h in v2_holdings:
        t = h["asset_type"]
        type_counts[t] = type_counts.get(t, 0) + 1
    print(f"\nMigration complete: {len(v2_holdings)} holdings")
    for t, c in sorted(type_counts.items()):
        print(f"  {t}: {c}")

    # Write
    if args.dry_run:
        print(f"\n[DRY RUN] Would write to {OUTPUT_FILE}")
        print(json.dumps(v2_holdings[0], indent=2)[:500] + "...")
    else:
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            json.dump(v2_doc, f, indent=2, ensure_ascii=False)
        print(f"\nWritten to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
