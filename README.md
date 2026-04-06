# Weekly Portfolio Intelligence Memo

Automated weekly intelligence system for Muir Station Capital. Searches for material developments on each portfolio holding using Claude with web search, compiles a formatted memo, and emails it via SendGrid.

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure environment variables

Copy `.env.example` to `.env` and fill in your keys:

```bash
cp .env.example .env
```

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Anthropic API key (Claude Sonnet 4.6 with web search) |
| `SENDGRID_API_KEY` | SendGrid API key for email delivery |
| `MEMO_RECIPIENTS` | Comma-separated recipient email addresses |
| `MEMO_FROM_EMAIL` | SendGrid verified sender address |

### 3. GitHub Actions (automated runs)

Add the four environment variables as **repository secrets** in GitHub Settings > Secrets and variables > Actions.

The workflow runs every Friday at 3:00 PM Eastern automatically. You can also trigger it manually from the Actions tab with optional test mode or single-holding filters.

## Usage

### Full run (all 57 holdings + email)

```bash
python weekly_memo.py
```

### Test mode (first 3 holdings only)

```bash
python weekly_memo.py --test
```

### Single holding (debugging)

```bash
python weekly_memo.py --holding "Celcuity"
```

### No email (print to stdout)

```bash
python weekly_memo.py --no-email --test
```

### Save to file

```bash
python weekly_memo.py --output memo.md --no-email
```

All runs automatically save to the `archive/` directory.

## Portfolio

Holdings are defined in `portfolio_combined.json` (v2 schema) — 57 holdings across 5 asset types:

- **Public Equities** (9) — individual stocks and ETFs
- **Evergreen Funds** (7) — open-ended fund allocations
- **Drawdown Funds** (14) — committed capital vehicles
- **Direct Investments** (20) — private company positions
- **Special Situations** (7) — liquidation prefs, barrels, co-investments

Each holding includes structured fields for investment context, key people, monitoring profile, search configuration, and workflow flags.

## How it works

1. Reads all holdings from `portfolio_combined.json` (v2 schema with taxonomy, global defaults, and flat holdings array)
2. For each holding (sequentially, one at a time), calls Claude Sonnet 4.6 with web search enabled
3. The prompt instructs Claude to act as a senior investment analyst and only report material, actionable developments
4. Holdings with no material developments are omitted from the memo
5. Results are compiled into a formatted memo with consolidated action items, grouped by asset type
6. Memo is emailed via SendGrid and archived locally

## Notes

- **This repo is PRIVATE** — it contains sensitive portfolio data
- Each API call uses `web_search_20250305` tool for real-time information
- Holdings are processed sequentially to prevent the LLM from skipping any
- Retry logic handles rate limits and transient API errors (3 attempts with backoff)
- The memo includes an AI-generated disclaimer footer
