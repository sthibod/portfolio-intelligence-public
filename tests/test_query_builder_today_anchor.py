"""Regression guard: every prompt must open with a current-date anchor.

The model has no internal clock and defaults to its training prior when asked
"what's today." That produced a 'today is April 17, 2025' hallucination in a
real run. These tests assert that every prompt-building path injects TODAY
with the current ISO date so the model can anchor against it.
"""

from __future__ import annotations

import re
from datetime import datetime

from conftest import make_config
from query_builder import (
    build_prompt,
    build_screening_prompt,
    _today_anchor,
)


TODAY_PREFIX = "TODAY: "
ISO_PATTERN = re.compile(r"TODAY:\s+(\d{4}-\d{2}-\d{2})")


def test_anchor_contains_iso_date_and_rule():
    anchor = _today_anchor()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    assert today_iso in anchor
    # Rule fragment: the model is told to distrust its own "today"
    assert "Do NOT state any other date" in anchor


def test_build_prompt_starts_with_today():
    cfg = make_config()
    prompt = build_prompt(cfg)
    assert prompt.startswith(TODAY_PREFIX), (
        f"Prompt must start with TODAY anchor; got first 80 chars: {prompt[:80]!r}"
    )
    m = ISO_PATTERN.search(prompt)
    assert m is not None
    assert m.group(1) == datetime.now().strftime("%Y-%m-%d")


def test_build_screening_prompt_contains_today():
    cfg = make_config()
    prompt = build_screening_prompt(cfg)
    m = ISO_PATTERN.search(prompt)
    assert m is not None
    assert m.group(1) == datetime.now().strftime("%Y-%m-%d")


def test_today_appears_before_holding_header():
    cfg = make_config()
    prompt = build_prompt(cfg)
    today_idx = prompt.find(TODAY_PREFIX)
    holding_idx = prompt.find("HOLDING:")
    assert today_idx != -1 and holding_idx != -1
    assert today_idx < holding_idx, "TODAY anchor must appear before the HOLDING header"
