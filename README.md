# Portfolio Intelligence Pipeline

Automated weekly intelligence system that monitors portfolio holdings for material developments using Claude with web search, compiles formatted memos, and delivers them via email.

## What it does

For each holding in your portfolio, the pipeline:

1. **Screens** holdings for material developments using Claude Haiku (fast, cheap pre-filter)
2. **Researches** material holdings via Claude Sonnet with multi-turn agentic search (SEC EDGAR, web, social media)
3. **Extracts** structured events with materiality scores, dedup fingerprints, and source attribution
4. **Deduplicates** against prior runs so you only see new developments
5. **Synthesizes** cross-portfolio connections (shared exposures, contradictory signals)
6. **Renders** two memos: an executive summary and a full investment team memo (PDF)
7. **Delivers** via email and archives locally

## Getting started

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure environment

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

| Variable | Description |
|---|---|
| `ORG_NAME` | Your organization name (appears in memo headers and footers) |
| `ANTHROPIC_API_KEY` | Anthropic API key (Claude with web search) |
| `SENDGRID_API_KEY` | SendGrid API key for email delivery |
| `MEMO_RECIPIENTS` | Comma-separated recipient email addresses |
| `MEMO_FROM_EMAIL` | SendGrid verified sender address |

### 3. Customize your portfolio

Edit `portfolio_combined.json` to define your holdings. The included file contains 5 sample holdings demonstrating each asset type. Each holding specifies:

- **Identity**: name, ticker, aliases, asset type
- **Investment context**: thesis, key debate, risk tags
- **Key people**: executives to monitor with priority levels
- **Search config**: include/exclude terms, disambiguation, preferred sources
- **Monitoring profile**: priority event types, recency window
- **Workflow flags**: enable/disable features per holding

### 4. Customize prompts

All analytical prompts are in the `prompts/` directory as editable `.md` files:

| File | What it controls |
|---|---|
| `prompts/system_prompt.md` | Analyst role, materiality rubric, scoring calibration, event schema |
| `prompts/agent_instructions.md` | Multi-turn research methodology |
| `prompts/screening.md` | Haiku fast-pass materiality definition |
| `prompts/synthesis.md` | Cross-portfolio connection analysis |
| `prompts/strategies/*.md` | Asset-type-specific search categories and source guidance |

## Usage

### Full run (all holdings + email)

```bash
python main.py
```

### Test mode (first 3 holdings, no email)

```bash
python main.py --test --no-email
```

### Single holding

```bash
python main.py --holding "Apex Minerals"
```

### Skip screening (run all holdings through triage)

```bash
python main.py --no-screening
```

### Skip agent deep-dive (single-shot research only)

```bash
python main.py --no-agent
```

## Architecture

See `workflow_diagram.html` for a visual walkthrough of the full pipeline.

The pipeline consists of 13 Python modules:

| Module | Role |
|---|---|
| `main.py` | Orchestrator and entry point |
| `config_loader.py` | Portfolio schema parser and validator |
| `schema_validation.py` | JSON schema enforcement |
| `prompt_loader.py` | Loads prompt templates from `prompts/` directory |
| `query_builder.py` | Assembles research prompts from config + strategy profiles |
| `research_client.py` | Claude API calls (single-shot, screening, synthesis) |
| `research_agent.py` | Multi-turn agentic research loop with SEC EDGAR and completeness tools |
| `batch_client.py` | Claude Batch API integration for triage phase |
| `event_parser.py` | Structured event extraction and validation |
| `event_selector.py` | Materiality filtering and dedup classification |
| `memory_manager.py` | Event memory, watch triggers, and legacy memo memory |
| `memo_renderer.py` | Markdown memo compilation (executive summary + team memo) |
| `delivery.py` | PDF generation, email dispatch, and archival |
| `action_feedback.py` | Action item tracking with analyst round-trip via Excel |

## GitHub Actions

Add the environment variables as **repository secrets** and the workflow will run automatically on schedule. You can also trigger it manually from the Actions tab.

## Sample holdings

The included `portfolio_combined.json` contains 5 fictional holdings for demonstration:

1. **Apex Minerals Corp.** (public_equity) -- gold miner with expansion thesis
2. **Northwind Global Fund** (evergreen_fund) -- equity long/short hedge fund
3. **Terravolt Energy** (direct_investment) -- clean energy startup
4. **Redwood Capital Partners II** (drawdown_fund) -- lower mid-market buyout fund
5. **Cogsworth Royalties LLC** (special_situation) -- video game revenue royalty

Replace these with your actual portfolio holdings to get started.
