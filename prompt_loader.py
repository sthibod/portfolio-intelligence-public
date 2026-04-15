"""
Prompt loader — reads prompt templates from the prompts/ directory.

Prompts are stored as plain .md files so users can customize the analytical
framework, scoring rubrics, search categories, and tone without editing Python.
"""

import logging
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"


@lru_cache(maxsize=32)
def load_prompt(name: str) -> str:
    """Load a prompt template from prompts/{name}.md.

    Returns the file contents as a string, stripped of leading/trailing whitespace.
    Raises FileNotFoundError if the prompt file does not exist.
    """
    path = PROMPTS_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Prompt file not found: {path}")
    text = path.read_text(encoding="utf-8").strip()
    log.debug("Loaded prompt '%s' (%d chars)", name, len(text))
    return text


@lru_cache(maxsize=16)
def load_strategy(name: str) -> dict:
    """Load a strategy profile from prompts/strategies/{name}.md.

    Strategy files use a --- delimiter to separate sections:
      - Everything before --- is the search_categories text
      - Lines after --- contain key: value pairs (source_hints, recency_instruction)

    Returns a dict with keys: search_categories, source_hints, recency_instruction.
    """
    path = PROMPTS_DIR / "strategies" / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Strategy file not found: {path}")
    text = path.read_text(encoding="utf-8").strip()

    if "---" in text:
        categories_part, metadata_part = text.split("---", 1)
    else:
        categories_part = text
        metadata_part = ""

    result = {
        "search_categories": categories_part.strip(),
        "source_hints": "",
        "recency_instruction": "Search for developments over the past {recency_days} days.",
    }

    for line in metadata_part.strip().splitlines():
        line = line.strip()
        if line.startswith("source_hints:"):
            result["source_hints"] = line.split(":", 1)[1].strip()
        elif line.startswith("recency_instruction:"):
            result["recency_instruction"] = line.split(":", 1)[1].strip()

    log.debug("Loaded strategy '%s' (%d category chars)", name, len(result["search_categories"]))
    return result


def load_follow_up_prompts() -> tuple[str, str]:
    """Load follow-up prompt templates.

    The follow_up.md file uses --- to separate the user prompt template
    from the system prompt. Returns (user_template, system_prompt).
    """
    text = load_prompt("follow_up")
    if "---" in text:
        user_part, system_part = text.split("---", 1)
        user_template = user_part.strip()
        # Parse "system: ..." line
        system_prompt = ""
        for line in system_part.strip().splitlines():
            line = line.strip()
            if line.startswith("system:"):
                system_prompt = line.split(":", 1)[1].strip()
        return user_template, system_prompt
    return text, "You are a research analyst resolving a specific follow-up question about a portfolio holding. Be concise and factual."
