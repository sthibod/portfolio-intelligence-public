"""
Research agent — multi-turn agentic research loop for deep-dive holdings research.

Replaces the single-shot query_holding() call for holdings with material findings.
Uses an explicit tool-use loop on the Messages API with web_search, SEC EDGAR
search, and a research completeness evaluator.

Budget-controlled: hard limits on turns, tokens, and wall-clock time per holding.
"""

import json
import logging
import time
import urllib.parse
from dataclasses import dataclass, field

import anthropic

from research_client import CreditExhaustedError

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MODEL = "claude-sonnet-4-6"
MAX_TOKENS_PER_TURN = 8192

# SEC EDGAR FULL-TEXT search API (free, public, 10 req/sec)
EDGAR_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
EDGAR_USER_AGENT = "MuirStationCapital research@muirstationcapital.com"


# ---------------------------------------------------------------------------
# Budget and result containers
# ---------------------------------------------------------------------------
@dataclass
class AgentBudget:
    """Per-holding budget for the agent research loop."""

    max_turns: int = 8
    max_input_tokens: int = 80_000
    max_output_tokens: int = 32_000
    max_searches: int = 8
    timeout_seconds: float = 180.0

    @classmethod
    def from_priority(cls, priority_tier: str) -> "AgentBudget":
        """Create a budget based on holding priority tier.

        Token budgets sized for server-side web_search: each search injects
        ~25-30K tokens of page content, so max_input_tokens ≈ prompt overhead
        + (max_searches * 30K).  max_uses on web_search tool enforces the
        search cap at the API level.
        """
        if priority_tier == "high":
            return cls(max_turns=12, max_input_tokens=400_000, max_searches=12, timeout_seconds=240.0)
        elif priority_tier == "low":
            return cls(max_turns=5, max_input_tokens=175_000, max_searches=5, timeout_seconds=120.0)
        else:  # medium (default)
            return cls(max_turns=8, max_input_tokens=275_000, max_searches=8, timeout_seconds=180.0)


@dataclass
class AgentResult:
    """Result of an agent research loop for a single holding."""

    raw_text: str
    model: str
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    turns_used: int = 0
    searches_used: int = 0
    tools_used: dict = field(default_factory=dict)
    duration_seconds: float = 0.0
    no_material: bool = False
    terminated_by: str = "agent_complete"  # agent_complete | budget_turns | budget_tokens | timeout


# ---------------------------------------------------------------------------
# Custom tool definitions (for Claude tool_use)
# ---------------------------------------------------------------------------
SEC_EDGAR_TOOL = {
    "name": "sec_edgar_search",
    "description": (
        "Search the SEC EDGAR full-text search index for filings mentioning "
        "a company, person, or topic. Returns filing metadata (type, date, "
        "company, URL, excerpt). Use this for 10-K, 10-Q, 8-K, proxy, 13F, "
        "Form 4, Form D, and other SEC filings. More reliable than web search "
        "for regulatory filings."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query — company name, ticker, person name, or topic.",
            },
            "forms": {
                "type": "string",
                "description": (
                    "Comma-separated form types to filter (e.g., '10-K,10-Q,8-K'). "
                    "Leave empty for all form types."
                ),
            },
            "date_range": {
                "type": "string",
                "description": (
                    "Date range filter in format 'YYYY-MM-DD,YYYY-MM-DD' (start,end). "
                    "Leave empty for recent filings."
                ),
            },
        },
        "required": ["query"],
    },
}

COMPLETENESS_TOOL = {
    "name": "evaluate_research_completeness",
    "description": (
        "Self-assessment tool. Call this BEFORE producing your final output to "
        "evaluate which search categories from your mandate have been covered "
        "vs. which have gaps. Returns a checklist. If gaps exist in high-priority "
        "categories, conduct additional searches before finalizing."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "categories_searched": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of search categories you have already covered.",
            },
            "findings_summary": {
                "type": "string",
                "description": "Brief summary of what you found so far.",
            },
        },
        "required": ["categories_searched", "findings_summary"],
    },
}


# ---------------------------------------------------------------------------
# Tool execution
# ---------------------------------------------------------------------------
def _execute_sec_edgar_search(params: dict) -> str:
    """Execute a search against the SEC EDGAR full-text search API."""
    import urllib.request

    query = params.get("query", "")
    if not query:
        return json.dumps({"error": "Query is required"})

    forms = params.get("forms", "")
    date_range = params.get("date_range", "")

    # Use the EDGAR FULL-TEXT search API (efts)
    efts_params = {"q": query}
    if forms:
        efts_params["forms"] = forms
    if date_range and "," in date_range:
        parts = date_range.split(",", 1)
        efts_params["dateRange"] = "custom"
        efts_params["startdt"] = parts[0].strip()
        efts_params["enddt"] = parts[1].strip()

    url = f"https://efts.sec.gov/LATEST/search-index?{urllib.parse.urlencode(efts_params)}"

    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": EDGAR_USER_AGENT, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())

        # Extract top 10 hits
        hits = data.get("hits", {}).get("hits", [])[:10]
        results = []
        for hit in hits:
            source = hit.get("_source", {})
            # Build a reliable filing URL
            adsh = source.get("adsh", "")
            entity_id = source.get("entity_id", "")
            filing_url = ""
            if adsh and entity_id:
                adsh_clean = adsh.replace("-", "")
                filing_url = f"https://www.sec.gov/Archives/edgar/data/{entity_id}/{adsh_clean}/{adsh}-index.htm"

            results.append({
                "form_type": source.get("form_type", ""),
                "entity_name": source.get("entity_name", ""),
                "file_date": source.get("file_date", ""),
                "period_of_report": source.get("period_of_report", ""),
                "filing_url": filing_url,
            })

        if not results:
            return json.dumps({"results": [], "message": f"No SEC filings found for '{query}'"})

        return json.dumps({"results": results, "total_hits": data.get("hits", {}).get("total", {}).get("value", 0)})

    except Exception as e:
        log.warning("SEC EDGAR search failed for '%s': %s", query, e)
        return json.dumps({"error": f"SEC EDGAR search failed: {e}. Fall back to web search for SEC filings."})


def _execute_completeness_check(params: dict, search_categories: list[str]) -> str:
    """Evaluate research completeness against the holding's search categories."""
    covered = set(c.lower().strip() for c in params.get("categories_searched", []))
    findings = params.get("findings_summary", "")

    checklist = []
    gaps = []
    for cat in search_categories:
        cat_lower = cat.lower().strip()
        # Check if any covered category is a substring match
        is_covered = any(c in cat_lower or cat_lower in c for c in covered)
        status = "COVERED" if is_covered else "GAP"
        checklist.append(f"[{status}] {cat}")
        if not is_covered:
            gaps.append(cat)

    result = {
        "checklist": checklist,
        "gaps": gaps,
        "coverage_pct": round((len(search_categories) - len(gaps)) / max(len(search_categories), 1) * 100),
        "recommendation": (
            "All priority categories covered. You may finalize your output."
            if not gaps
            else f"Gaps in {len(gaps)} categories. Consider searching for: {'; '.join(gaps)}"
        ),
    }
    return json.dumps(result)


def _execute_tool(
    tool_name: str,
    tool_input: dict,
    search_categories: list[str],
) -> str:
    """Dispatch tool execution by name."""
    if tool_name == "sec_edgar_search":
        return _execute_sec_edgar_search(tool_input)
    elif tool_name == "evaluate_research_completeness":
        return _execute_completeness_check(tool_input, search_categories)
    else:
        return json.dumps({"error": f"Unknown tool: {tool_name}"})


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------
def research_holding(
    client: anthropic.Anthropic,
    config,  # HoldingConfig
    system_prompt: str,
    user_prompt: str,
    search_categories: list[str],
    budget: AgentBudget | None = None,
    model: str = MODEL,
) -> AgentResult:
    """
    Run a multi-turn agentic research loop for a single holding.

    The agent can use web_search, sec_edgar_search, and
    evaluate_research_completeness. The loop terminates when:
    - The agent produces its final output (stop_reason == "end_turn")
    - Any hard budget limit is hit (turns, tokens, timeout)

    Returns an AgentResult with the final text output and usage metrics.
    """
    if budget is None:
        budget = AgentBudget.from_priority(getattr(config, "priority_tier", "medium"))

    result = AgentResult(raw_text="", model=model)
    start_time = time.time()

    # Tools: web_search (server-side, capped by max_uses) + our custom tools
    tools = [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": budget.max_searches},
        SEC_EDGAR_TOOL,
        COMPLETENESS_TOOL,
    ]

    messages = [{"role": "user", "content": user_prompt}]

    for turn in range(budget.max_turns):
        # Check wall-clock timeout
        elapsed = time.time() - start_time
        if elapsed >= budget.timeout_seconds:
            log.warning(
                "Agent timeout for %s after %.1fs (%d turns)",
                config.holding_name, elapsed, turn,
            )
            result.terminated_by = "timeout"
            break

        # Check token budget
        if result.total_input_tokens >= budget.max_input_tokens:
            log.warning(
                "Agent input token budget exhausted for %s (%d tokens, %d turns)",
                config.holding_name, result.total_input_tokens, turn,
            )
            result.terminated_by = "budget_tokens"
            break

        # Check search budget
        if result.searches_used >= budget.max_searches:
            log.info(
                "Agent search budget reached for %s (%d searches, %d turns)",
                config.holding_name, result.searches_used, turn,
            )
            result.terminated_by = "budget_searches"
            break

        # If near budget limit, signal the agent to wrap up
        turns_remaining = budget.max_turns - turn
        searches_remaining = budget.max_searches - result.searches_used
        force_output = turns_remaining <= 2 or searches_remaining <= 1

        try:
            # Build the API call
            create_kwargs = {
                "model": model,
                "max_tokens": MAX_TOKENS_PER_TURN,
                "system": system_prompt,
                "tools": tools,
                "messages": messages,
            }

            # If forcing output, add a nudge
            if force_output and turn > 0:
                # Append a system-level nudge as a user message
                messages.append({
                    "role": "user",
                    "content": (
                        "You are running low on your research budget. "
                        "Please produce your final structured output now — "
                        "the ```json event array followed by the markdown briefing. "
                        "Do not conduct additional searches."
                    ),
                })

            response = client.messages.create(**create_kwargs)

        except anthropic.RateLimitError as e:
            wait = 60
            retry_after = getattr(e, "response", None)
            if retry_after and hasattr(retry_after, "headers"):
                wait = int(retry_after.headers.get("retry-after", 60))
            wait = max(wait, 30)
            log.warning(
                "Rate limited during agent loop for %s (turn %d). Waiting %ds...",
                config.holding_name, turn, wait,
            )
            time.sleep(wait)
            continue  # Retry the same turn

        except anthropic.APIError as e:
            if "credit balance is too low" in str(e):
                raise CreditExhaustedError(
                    f"Credit balance too low. Agent loop for: {config.holding_name}"
                ) from e
            log.error(
                "API error during agent loop for %s (turn %d): %s",
                config.holding_name, turn, e,
            )
            result.terminated_by = f"api_error:{type(e).__name__}"
            break

        # Track usage
        usage = response.usage
        result.total_input_tokens += getattr(usage, "input_tokens", 0)
        result.total_output_tokens += getattr(usage, "output_tokens", 0)
        result.cache_creation_input_tokens += getattr(usage, "cache_creation_input_tokens", 0)
        result.cache_read_input_tokens += getattr(usage, "cache_read_input_tokens", 0)
        result.turns_used = turn + 1
        result.model = response.model

        # Process response content
        assistant_content = response.content
        text_parts = []
        tool_uses = []

        for block in assistant_content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_uses.append(block)
            elif block.type == "web_search_tool_result":
                # Server-side web search result — already processed by the API
                result.searches_used += 1
                result.tools_used["web_search"] = result.tools_used.get("web_search", 0) + 1

        current_text = "\n".join(text_parts).strip()

        # Check stop reason
        if response.stop_reason == "end_turn":
            # Agent is done — extract final output
            result.raw_text = current_text
            result.no_material = (
                not current_text or "NO MATERIAL DEVELOPMENTS" in current_text.upper()
            )
            result.terminated_by = "agent_complete"
            break

        if not tool_uses:
            # No tool calls and not end_turn — treat as done
            result.raw_text = current_text
            result.no_material = (
                not current_text or "NO MATERIAL DEVELOPMENTS" in current_text.upper()
            )
            result.terminated_by = "agent_complete"
            break

        # Execute tool calls and build tool_result messages
        # First, add the assistant's message to the conversation
        messages.append({"role": "assistant", "content": assistant_content})

        tool_results = []
        for tool_use in tool_uses:
            tool_name = tool_use.name

            if tool_name == "web_search":
                # Server-side tool — the API handles execution and returns results
                # in the response content. We don't need to execute it ourselves.
                # This case shouldn't normally occur since web_search results come
                # back as web_search_tool_result blocks, not tool_use blocks.
                continue

            # Execute custom tools
            tool_result_content = _execute_tool(
                tool_name, tool_use.input, search_categories
            )
            result.tools_used[tool_name] = result.tools_used.get(tool_name, 0) + 1

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_use.id,
                "content": tool_result_content,
            })

        if tool_results:
            messages.append({"role": "user", "content": tool_results})

    else:
        # Loop exhausted without break — hit max turns
        result.terminated_by = "budget_turns"
        log.warning(
            "Agent hit max turns (%d) for %s",
            budget.max_turns, config.holding_name,
        )

    # If we terminated without capturing output, grab whatever text we have
    if not result.raw_text:
        # Try to extract text from the last assistant message
        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                content = msg.get("content", [])
                if isinstance(content, list):
                    parts = [b.text for b in content if hasattr(b, "text")]
                    result.raw_text = "\n".join(parts).strip()
                elif isinstance(content, str):
                    result.raw_text = content.strip()
                if result.raw_text:
                    break

    # Strip any preamble text before the ```json block or first heading.
    # The agent sometimes emits reasoning before the structured output.
    if result.raw_text:
        import re
        json_fence = re.search(r"```json", result.raw_text)
        if json_fence and json_fence.start() > 0:
            preamble = result.raw_text[:json_fence.start()].strip()
            if preamble:
                log.debug(
                    "Stripped %d-char preamble from agent output for %s",
                    len(preamble), config.holding_name,
                )
                result.raw_text = result.raw_text[json_fence.start():]

    result.duration_seconds = round(time.time() - start_time, 2)

    log.info(
        "Agent finished for %s: %d turns, %d searches, %d input tokens, "
        "%.1fs, terminated_by=%s",
        config.holding_name,
        result.turns_used,
        result.searches_used,
        result.total_input_tokens,
        result.duration_seconds,
        result.terminated_by,
    )

    return result
