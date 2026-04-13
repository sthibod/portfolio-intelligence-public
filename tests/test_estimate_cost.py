"""Tests for estimate_token_cost — USD cost math from token counts."""

import pytest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from main import estimate_token_cost


class TestEstimateTokenCost:
    def test_input_only(self):
        # 1M input tokens at $3/M = $3.00
        cost = estimate_token_cost(1_000_000, 0)
        assert abs(cost - 3.0) < 0.001

    def test_output_only(self):
        # 1M output tokens at $15/M = $15.00
        cost = estimate_token_cost(0, 1_000_000)
        assert abs(cost - 15.0) < 0.001

    def test_cache_create_surcharge(self):
        # 1M input with all tokens being cache_create
        # Base: $3.00, delta: +$0.75 = $3.75
        cost = estimate_token_cost(1_000_000, 0, cache_create_tokens=1_000_000)
        assert abs(cost - 3.75) < 0.001

    def test_cache_read_discount(self):
        # 1M input with all tokens being cache_read
        # Base: $3.00, delta: -$2.70 = $0.30
        cost = estimate_token_cost(1_000_000, 0, cache_read_tokens=1_000_000)
        assert abs(cost - 0.30) < 0.001

    def test_search_cost(self):
        # 100 searches at $0.01 each = $1.00
        cost = estimate_token_cost(0, 0, search_count=100)
        assert abs(cost - 1.0) < 0.001

    def test_combined(self):
        # 500K input + 100K output + 10 searches
        # Input: 0.5M * $3 = $1.50
        # Output: 0.1M * $15 = $1.50
        # Searches: 10 * $0.01 = $0.10
        # Total: $3.10
        cost = estimate_token_cost(500_000, 100_000, search_count=10)
        assert abs(cost - 3.10) < 0.001

    def test_zero_inputs(self):
        cost = estimate_token_cost(0, 0)
        assert cost == 0.0
