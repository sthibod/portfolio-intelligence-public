"""
Schema validation and normalization for portfolio_combined.json (v2 schema).

Validates required fields, enforces enums, normalizes arrays, and reports
errors with clear messages. Called at pipeline startup before any processing.
"""

import logging
from collections import Counter

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Allowed enum values
# ---------------------------------------------------------------------------
VALID_ASSET_TYPES = {
    "public_equity",
    "evergreen_fund",
    "drawdown_fund",
    "direct_investment",
    "special_situation",
    "other",
}

VALID_PRIORITY_TIERS = {"high", "medium", "low"}

VALID_STATUSES = {"active", "inactive"}

VALID_PEOPLE_PRIORITIES = {"high", "medium", "low"}

# Holding-level required fields
REQUIRED_HOLDING_FIELDS = [
    "holding_id",
    "holding_name",
    "asset_type",
    "status",
    "identifiers",
    "search_config",
    "workflow_config",
]

# Workflow config required boolean flags
REQUIRED_WORKFLOW_FLAGS = [
    "enable_web_search",
    "enable_person_monitoring",
    "enable_sector_context",
    "emit_executive_summary",
    "emit_team_memo",
    "include_in_weekly_run",
]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate_portfolio_config(portfolio: dict) -> list[str]:
    """
    Validate the full portfolio config. Returns a list of error strings.
    Empty list means the portfolio is valid.
    """
    errors = []

    # Top-level structure
    if "holdings" not in portfolio:
        errors.append("Missing top-level 'holdings' array.")
        return errors

    holdings = portfolio["holdings"]
    if not isinstance(holdings, list):
        errors.append("'holdings' must be a JSON array.")
        return errors

    if not holdings:
        errors.append("'holdings' array is empty.")
        return errors

    # Check unique holding_ids
    ids = [h.get("holding_id", "") for h in holdings]
    id_counts = Counter(ids)
    for hid, count in id_counts.items():
        if count > 1:
            errors.append(f"Duplicate holding_id: '{hid}' appears {count} times.")
        if not hid:
            errors.append("Found holding with empty or missing holding_id.")

    # Load taxonomy event types if available
    taxonomy = portfolio.get("taxonomy", {})
    valid_event_types = set(taxonomy.get("event_types", []))

    # Per-holding validation
    for i, h in enumerate(holdings):
        hid = h.get("holding_id", f"<index {i}>")
        prefix = f"[{hid}]"

        # Required fields
        for field in REQUIRED_HOLDING_FIELDS:
            if field not in h or h[field] is None:
                errors.append(f"{prefix} Missing required field: '{field}'.")

        # Enum: asset_type
        asset_type = h.get("asset_type")
        if asset_type and asset_type not in VALID_ASSET_TYPES:
            errors.append(
                f"{prefix} Invalid asset_type: '{asset_type}'. "
                f"Must be one of: {sorted(VALID_ASSET_TYPES)}"
            )

        # Enum: priority_tier
        priority = h.get("priority_tier")
        if priority and priority not in VALID_PRIORITY_TIERS:
            errors.append(
                f"{prefix} Invalid priority_tier: '{priority}'. "
                f"Must be one of: {sorted(VALID_PRIORITY_TIERS)}"
            )

        # Enum: status
        status = h.get("status")
        if status and status not in VALID_STATUSES:
            errors.append(
                f"{prefix} Invalid status: '{status}'. "
                f"Must be one of: {sorted(VALID_STATUSES)}"
            )

        # Key people validation
        for j, person in enumerate(h.get("key_people", [])):
            p_name = person.get("name", f"<person {j}>")
            p_priority = person.get("priority")
            if p_priority and p_priority not in VALID_PEOPLE_PRIORITIES:
                errors.append(
                    f"{prefix} key_people['{p_name}']: Invalid priority '{p_priority}'. "
                    f"Must be one of: {sorted(VALID_PEOPLE_PRIORITIES)}"
                )

        # Validate event types against taxonomy (if taxonomy provided)
        if valid_event_types:
            mp = h.get("monitoring_profile", {})
            for et in mp.get("priority_event_types", []):
                if et not in valid_event_types:
                    errors.append(f"{prefix} Unknown priority_event_type: '{et}'.")
            for et in mp.get("secondary_event_types", []):
                if et not in valid_event_types:
                    errors.append(f"{prefix} Unknown secondary_event_type: '{et}'.")

        # Search config: must have non-empty search_terms_include
        sc = h.get("search_config", {})
        if isinstance(sc, dict):
            sti = sc.get("search_terms_include", [])
            if not sti or not isinstance(sti, list) or len(sti) == 0:
                errors.append(f"{prefix} search_config.search_terms_include is empty or missing.")

        # Workflow config: must have all 6 boolean flags
        wc = h.get("workflow_config", {})
        if isinstance(wc, dict):
            for flag in REQUIRED_WORKFLOW_FLAGS:
                if flag not in wc:
                    errors.append(f"{prefix} workflow_config missing required flag: '{flag}'.")
                elif not isinstance(wc[flag], bool):
                    errors.append(f"{prefix} workflow_config.{flag} must be a boolean.")

    return errors


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def _dedup_list(items: list) -> list:
    """Remove duplicates from a list while preserving order."""
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _strip_list(items: list) -> list:
    """Strip whitespace from string items in a list."""
    return [item.strip() if isinstance(item, str) else item for item in items]


def normalize_holding(holding: dict) -> dict:
    """
    Normalize a single holding in-place. Deduplicates arrays, strips whitespace,
    replaces None/empty with defaults, normalizes monitor_for to lowercase.
    Returns the same dict (mutated).
    """
    # Deduplicate and strip string arrays
    array_paths = [
        ("aliases",),
        ("investment_context", "risk_tags"),
        ("investment_context", "thesis_keywords"),
        ("search_config", "search_terms_include"),
        ("search_config", "search_terms_exclude"),
        ("search_config", "disambiguation_terms"),
        ("search_config", "preferred_source_domains"),
        ("search_config", "blocked_source_domains"),
        ("monitoring_profile", "priority_event_types"),
        ("monitoring_profile", "secondary_event_types"),
    ]

    for path in array_paths:
        obj = holding
        for key in path[:-1]:
            obj = obj.get(key, {})
            if not isinstance(obj, dict):
                break
        else:
            last_key = path[-1]
            if isinstance(obj, dict) and last_key in obj:
                val = obj[last_key]
                if isinstance(val, list):
                    obj[last_key] = _dedup_list(_strip_list(val))

    # Normalize key_people[].monitor_for to lowercase
    for person in holding.get("key_people", []):
        mf = person.get("monitor_for", [])
        if isinstance(mf, list):
            person["monitor_for"] = [m.lower().strip() for m in mf if isinstance(m, str)]

    # Ensure monitoring_profile defaults
    mp = holding.setdefault("monitoring_profile", {})
    mp.setdefault("priority_event_types", [])
    mp.setdefault("secondary_event_types", [])
    mp.setdefault("recency_days", 14)
    mp.setdefault("memory_days", 30)

    # Ensure investment_context defaults
    ic = holding.setdefault("investment_context", {})
    if isinstance(ic, dict):
        ic.setdefault("thesis_summary", "")
        ic.setdefault("why_we_own_it", "")
        ic.setdefault("key_debate", "")
        ic.setdefault("risk_tags", [])
        ic.setdefault("thesis_keywords", [])

    # Ensure search_config defaults
    sc = holding.setdefault("search_config", {})
    sc.setdefault("search_terms_include", [])
    sc.setdefault("search_terms_exclude", [])
    sc.setdefault("disambiguation_terms", [])
    sc.setdefault("preferred_source_types", [])
    sc.setdefault("preferred_source_domains", [])
    sc.setdefault("blocked_source_domains", [])
    sc.setdefault("search_strategy", "special_situation_standard")

    # Ensure workflow_config defaults
    wc = holding.setdefault("workflow_config", {})
    for flag in REQUIRED_WORKFLOW_FLAGS:
        wc.setdefault(flag, True)

    # Ensure notes defaults
    notes = holding.setdefault("notes", {})
    notes.setdefault("analyst_notes", "")
    notes.setdefault("known_false_positive_patterns", [])

    # Ensure description defaults
    desc = holding.setdefault("description", {})
    desc.setdefault("one_line", "")

    return holding


def normalize_portfolio(portfolio: dict) -> dict:
    """Normalize all holdings in a portfolio. Mutates in-place and returns it."""
    for holding in portfolio.get("holdings", []):
        normalize_holding(holding)
    return portfolio
