"""Tests for config_loader — schema loading, defaults, type mapping."""

import pytest
from config_loader import (
    holding_to_config,
    flatten_by_asset_type,
    find_holdings,
    ASSET_TYPE_LABELS,
    PRIORITY_RANK,
)


MINIMAL_HOLDING = {
    "holding_id": "TST_001",
    "holding_name": "Test Corp",
    "asset_type": "public_equity",
    "priority_tier": "high",
    "identifiers": {"ticker": "TST"},
}

FULL_HOLDING = {
    "holding_id": "FULL_001",
    "holding_name": "Full Corp",
    "display_name": "Full Corporation Inc.",
    "asset_type": "drawdown_fund",
    "subtype": "venture",
    "status": "active",
    "priority_tier": "medium",
    "identifiers": {"ticker": {"NYSE": "FUL", "TSX": "FUL.TO"}},
    "aliases": ["FullCo", "FC"],
    "description": {"one_line": "A full test holding"},
    "investment_context": {
        "thesis_summary": "Growth thesis",
        "why_we_own_it": "Undervalued",
        "key_debate": "Execution risk",
        "risk_tags": ["concentration", "liquidity"],
        "thesis_keywords": ["AI", "cloud"],
    },
    "monitoring_profile": {
        "priority_event_types": ["earnings", "executive_change"],
        "secondary_event_types": ["operational_update"],
        "recency_days": 21,
        "memory_days": 45,
    },
    "search_config": {
        "search_terms_include": ["Full Corp earnings"],
        "search_terms_exclude": ["Full Corp sports"],
        "search_strategy": "equity_standard",
    },
    "workflow_config": {
        "enable_web_search": True,
        "enable_person_monitoring": False,
        "emit_executive_summary": True,
        "include_in_weekly_run": True,
    },
    "key_people": [{"name": "Jane CEO", "title": "CEO", "priority": "high"}],
    "fund_family": "Accel_III",
    "fund_family_primary": True,
}


# ---------------------------------------------------------------------------
# Basic config extraction
# ---------------------------------------------------------------------------
class TestHoldingToConfig:
    def test_minimal_holding(self):
        config = holding_to_config(MINIMAL_HOLDING)
        assert config.holding_id == "TST_001"
        assert config.holding_name == "Test Corp"
        assert config.asset_type == "public_equity"
        assert config.priority_tier == "high"
        assert config.ticker == "TST"
        assert config.ticker_display == "TST"

    def test_full_holding(self):
        config = holding_to_config(FULL_HOLDING)
        assert config.holding_id == "FULL_001"
        assert config.display_name == "Full Corporation Inc."
        assert config.asset_type == "drawdown_fund"
        assert config.ticker == "FUL"  # first value from dict
        assert config.aliases == ["FullCo", "FC"]
        assert config.thesis_summary == "Growth thesis"
        assert config.priority_event_types == ["earnings", "executive_change"]
        assert config.recency_days == 21
        assert config.memory_days == 45
        assert config.fund_family == "Accel_III"
        assert config.fund_family_primary is True

    def test_missing_fields_get_defaults(self):
        config = holding_to_config({"holding_id": "X"})
        assert config.holding_name == ""
        assert config.asset_type == "other"
        assert config.priority_tier == "medium"
        assert config.ticker == ""
        assert config.ticker_display == "Private"
        assert config.recency_days == 14
        assert config.memory_days == 30
        assert config.enable_web_search is True

    def test_string_investment_context_compat(self):
        """Backward compat: plain string investment_context becomes thesis_summary."""
        holding = {**MINIMAL_HOLDING, "investment_context": "Simple thesis string"}
        config = holding_to_config(holding)
        assert config.thesis_summary == "Simple thesis string"

    def test_dict_ticker_extracts_first_value(self):
        config = holding_to_config(FULL_HOLDING)
        assert config.ticker in ("FUL", "FUL.TO")  # first from dict

    def test_asset_type_label_property(self):
        config = holding_to_config(MINIMAL_HOLDING)
        assert config.asset_type_label == "Public Equities"


# ---------------------------------------------------------------------------
# Sorting and search
# ---------------------------------------------------------------------------
class TestFlattenByAssetType:
    def test_sorts_by_type_then_priority(self):
        configs = [
            holding_to_config({**MINIMAL_HOLDING, "holding_id": "A", "priority_tier": "low", "asset_type": "other"}),
            holding_to_config({**MINIMAL_HOLDING, "holding_id": "B", "priority_tier": "high", "asset_type": "public_equity"}),
            holding_to_config({**MINIMAL_HOLDING, "holding_id": "C", "priority_tier": "medium", "asset_type": "public_equity"}),
        ]
        sorted_configs = flatten_by_asset_type(configs)
        assert sorted_configs[0].holding_id == "B"  # public_equity, high
        assert sorted_configs[1].holding_id == "C"  # public_equity, medium
        assert sorted_configs[2].holding_id == "A"  # other, low


class TestFindHoldings:
    def test_find_by_name(self):
        configs = [holding_to_config(MINIMAL_HOLDING)]
        matches = find_holdings(configs, "Test Corp")
        assert len(matches) == 1

    def test_find_by_alias(self):
        configs = [holding_to_config(FULL_HOLDING)]
        matches = find_holdings(configs, "FullCo")
        assert len(matches) == 1

    def test_case_insensitive(self):
        configs = [holding_to_config(MINIMAL_HOLDING)]
        matches = find_holdings(configs, "test corp")
        assert len(matches) == 1

    def test_no_match(self):
        configs = [holding_to_config(MINIMAL_HOLDING)]
        matches = find_holdings(configs, "Nonexistent")
        assert len(matches) == 0
