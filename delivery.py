"""
Delivery module — PDF generation, email dispatch via SMTP, and local archival.

Generates PDF attachments from markdown memos via weasyprint, sends a single
email with both PDFs attached (minimal body), and archives outputs locally.
"""

import html as html_escape_mod
import logging
import os
import re
import smtplib
import time
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from weasyprint import HTML

from config_loader import ORG_NAME
from memo_renderer import markdown_to_html

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SMTP config — defaults to SMTP2GO, overridable via environment
# ---------------------------------------------------------------------------
SMTP_HOST = os.environ.get("SMTP_HOST", "mail.smtp2go.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "2525"))
SMTP_TIMEOUT = int(os.environ.get("SMTP_TIMEOUT", "30"))
SMTP_MAX_ATTEMPTS = int(os.environ.get("SMTP_MAX_ATTEMPTS", "3"))
SMTP_RETRY_BACKOFF = int(os.environ.get("SMTP_RETRY_BACKOFF", "2"))


# ---------------------------------------------------------------------------
# Pipeline performance report
# ---------------------------------------------------------------------------
def _fmt_tokens(n: int) -> str:
    """Format token count for display (e.g. 1,234,567 -> '1.23M', 45000 -> '45K')."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}K"
    return str(n)


def _fmt_duration(seconds: float) -> str:
    """Format seconds as 'Xh Ym' or 'Xm Ys'."""
    if seconds >= 3600:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}h {m}m"
    m = int(seconds // 60)
    s = int(seconds % 60)
    return f"{m}m {s}s"


def generate_run_report(summary: dict) -> tuple[str, bytes]:
    """
    Generate a compact pipeline performance report from a run summary dict.

    Returns (html_string, pdf_bytes).
    """
    s = summary  # shorthand
    total = s.get("total_holdings", 0)
    processed = s.get("processed", 0)
    with_updates = s.get("with_updates", 0)
    no_material = s.get("no_material", 0)
    failed = s.get("failed", 0)
    duration = s.get("duration_seconds", 0)

    pct_updates = f"{with_updates / processed * 100:.0f}%" if processed else "0%"
    pct_no_material = f"{no_material / processed * 100:.0f}%" if processed else "0%"

    # Timing stats from holding_logs
    holding_logs = s.get("holding_logs", [])
    durations = [h["duration_seconds"] for h in holding_logs if h.get("duration_seconds", 0) > 0]
    avg_time = sum(durations) / len(durations) if durations else 0
    slowest = max(holding_logs, key=lambda h: h.get("duration_seconds", 0), default=None)
    fastest = min(
        (h for h in holding_logs if h.get("duration_seconds", 0) > 0),
        key=lambda h: h["duration_seconds"],
        default=None,
    )

    # Dedup
    dedup = s.get("dedup_totals", {})

    # Tokens & cost
    triage_in = s.get("triage_input_tokens", 0)
    triage_out = s.get("triage_output_tokens", 0)
    agent_in = s.get("agent_input_tokens", 0)
    agent_out = s.get("agent_output_tokens", 0)
    total_searches = s.get("total_searches", 0)
    search_cost = s.get("search_cost_usd", 0)
    est_cost = s.get("estimated_cost_usd", 0)
    max_budget = s.get("max_run_cost_usd", 80)
    budget_pct = s.get("budget_used_pct", 0)
    credit_exhausted = s.get("credit_exhausted", False)
    skipped = s.get("agent_candidates_skipped", 0)
    token_cost = est_cost - search_cost

    # Warning banners
    warnings_html = ""
    if credit_exhausted:
        credit_skipped = sum(1 for h in holding_logs if h.get("error", "") and "CreditExhausted" in h.get("error", ""))
        warnings_html += (
            '<div style="background:#fef2f2;border-left:4px solid #dc2626;padding:6px 10px;margin:6px 0;'
            'border-radius:4px;font-size:9pt;">'
            f'<strong>Credit Exhaustion:</strong> API credits were exhausted during this run. '
            f'{credit_skipped} holding(s) may have been skipped.'
            '</div>'
        )
    if skipped > 0:
        warnings_html += (
            '<div style="background:#fffbeb;border-left:4px solid #f59e0b;padding:6px 10px;margin:6px 0;'
            'border-radius:4px;font-size:9pt;">'
            f'<strong>Agent Budget Capped:</strong> {skipped} agent candidate(s) were skipped '
            f'because the remaining budget was insufficient.'
            '</div>'
        )
    if budget_pct >= 80 and not credit_exhausted:
        warnings_html += (
            '<div style="background:#fffbeb;border-left:4px solid #f59e0b;padding:6px 10px;margin:6px 0;'
            'border-radius:4px;font-size:9pt;">'
            f'<strong>High Budget Usage:</strong> {budget_pct:.0f}% of the ${max_budget:.0f} run budget '
            f'was consumed. Consider increasing <code>--max-run-cost</code> for future runs.'
            '</div>'
        )
    elif budget_pct >= 60 and not credit_exhausted:
        warnings_html += (
            '<div style="background:#f0fdf4;border-left:4px solid #22c55e;padding:6px 10px;margin:6px 0;'
            'border-radius:4px;font-size:9pt;">'
            f'<strong>Budget Note:</strong> {budget_pct:.0f}% of the ${max_budget:.0f} run budget was used.'
            '</div>'
        )

    # Failures section
    failures_html = ""
    failed_holdings = [h for h in holding_logs if h.get("error")]
    if failed_holdings:
        rows = "".join(
            f'<tr><td style="padding:4px 10px;border:1px solid #e5e7eb;">{h["holding_name"]}</td>'
            f'<td style="padding:4px 10px;border:1px solid #e5e7eb;font-size:10pt;color:#dc2626;">'
            f'{h["error"]}</td></tr>'
            for h in failed_holdings
        )
        failures_html = (
            '<h3 style="color:#dc2626;margin-top:18px;">Failures</h3>'
            '<table style="border-collapse:collapse;width:100%;font-size:11pt;">'
            '<tr style="background:#fef2f2;">'
            '<th style="padding:6px 10px;border:1px solid #e5e7eb;text-align:left;">Holding</th>'
            '<th style="padding:6px 10px;border:1px solid #e5e7eb;text-align:left;">Error</th></tr>'
            f'{rows}</table>'
        )

    run_date = datetime.fromisoformat(s.get("run_date", datetime.now().isoformat()))
    date_display = run_date.strftime("%B %d, %Y")

    # Compact styles for single-page layout
    ts = 'style="border-collapse:collapse;width:100%;font-size:9.5pt;margin-bottom:10px;"'
    th = 'style="padding:3px 8px;border:1px solid #e5e7eb;text-align:left;background:#f9fafb;font-weight:600;"'
    td_r = 'style="padding:3px 8px;border:1px solid #e5e7eb;text-align:right;font-variant-numeric:tabular-nums;"'
    h3s = 'style="font-size:10.5pt;margin:10px 0 4px 0;color:#374151;"'

    html_body = f"""
    <h1 style="font-size:14pt;margin:0 0 2px 0;">Pipeline Performance Report</h1>
    <p style="color:#6b7280;font-size:9.5pt;margin:0 0 8px 0;">{date_display} &mdash; {_fmt_duration(duration)} runtime</p>

    {warnings_html}

    <div style="display:flex;gap:12px;">
      <div style="flex:1;">
        <h3 {h3s}>Run Overview</h3>
        <table {ts}>
          <tr><td {th}>Holdings Processed</td><td {td_r}>{processed} / {total}</td></tr>
          <tr><td {th}>With Updates</td><td {td_r}>{with_updates} ({pct_updates})</td></tr>
          <tr><td {th}>No Material</td><td {td_r}>{no_material} ({pct_no_material})</td></tr>
          <tr><td {th}>Failed</td><td {td_r}>{failed}</td></tr>
        </table>

        <h3 {h3s}>Event Intelligence</h3>
        <table {ts}>
          <tr><td {th}>Events Found / Selected</td><td {td_r}>{s.get("events_total", 0)} / {s.get("events_selected", 0)}</td></tr>
          <tr><td {th}>Suppressed (dedup)</td><td {td_r}>{s.get("events_suppressed", 0)}</td></tr>
          <tr><td {th}>New / Dup / Update / Esc</td>
              <td {td_r}>{dedup.get("new", 0)} / {dedup.get("duplicate", 0)} / {dedup.get("update", 0)} / {dedup.get("escalation", 0)}</td></tr>
        </table>

        <h3 {h3s}>Timing</h3>
        <table {ts}>
          <tr><td {th}>Avg per Holding</td><td {td_r}>{avg_time:.0f}s</td></tr>
          <tr><td {th}>Slowest</td><td {td_r}>{f'{slowest["holding_name"]} ({slowest["duration_seconds"]:.0f}s)' if slowest else "N/A"}</td></tr>
          <tr><td {th}>Fastest</td><td {td_r}>{f'{fastest["holding_name"]} ({fastest["duration_seconds"]:.0f}s)' if fastest else "N/A"}</td></tr>
        </table>
      </div>

      <div style="flex:1;">
        <h3 {h3s}>Cost &amp; Token Usage</h3>
        <table {ts}>
          <tr><td {th}>Triage Tokens (in / out)</td><td {td_r}>{_fmt_tokens(triage_in)} / {_fmt_tokens(triage_out)}</td></tr>
          <tr><td {th}>Agent Tokens (in / out)</td><td {td_r}>{_fmt_tokens(agent_in)} / {_fmt_tokens(agent_out)}</td></tr>
          <tr><td {th}>Total Tokens</td><td {td_r}>{_fmt_tokens(s.get("total_tokens", 0))}</td></tr>
          <tr><td {th}>Web Searches</td><td {td_r}>{total_searches}</td></tr>
        </table>

        <h3 {h3s}>Cost Breakdown</h3>
        <table {ts}>
          <tr><td {th}>Token Cost</td><td {td_r}>${token_cost:.2f}</td></tr>
          <tr><td {th}>Search Cost</td><td {td_r}>${search_cost:.2f}</td></tr>
          <tr style="font-weight:600;"><td {th}>Total Cost</td><td {td_r}>${est_cost:.2f}</td></tr>
        </table>
      </div>
    </div>

    {failures_html}

    <p style="color:#9ca3af;font-size:8pt;margin-top:12px;">
      Generated by {ORG_NAME} portfolio intelligence pipeline.
    </p>
    """

    full_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  @page {{
    size: letter;
    margin: 0.6in 0.65in;
  }}
  body {{
    font-family: 'Helvetica Neue', Arial, sans-serif;
    font-size: 9.5pt;
    line-height: 1.4;
    color: #1a1a1a;
  }}
</style>
</head>
<body>
{html_body}
</body>
</html>"""

    pdf_bytes = HTML(string=full_html).write_pdf()
    return full_html, pdf_bytes


# ---------------------------------------------------------------------------
# PDF generation
# ---------------------------------------------------------------------------
def _extract_cover_fields(markdown_text: str) -> tuple[dict, str]:
    """Pull the document title, subtitle, and metadata lines out of the top of
    the markdown so they can be rendered as a cover page. Returns a dict of
    cover fields and the markdown remaining after the first horizontal rule.

    The pipeline writes memos with a stable top-of-document pattern:
        # <title>
        ### <subtitle>
        **Coverage Period:** <range>
        **Generated:** <date>
        **<N> of <M> holdings with material updates**
        ---
        <body...>
    """
    fields = {
        "title": "Weekly Portfolio Intelligence Memo",
        "subtitle": ORG_NAME,
        "coverage": "",
        "generated": "",
        "summary": "",
    }
    lines = markdown_text.split("\n")
    body_start = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "---":
            body_start = idx + 1
            break
        if stripped.startswith("# ") and not stripped.startswith("## "):
            fields["title"] = stripped[2:].strip()
        elif stripped.startswith("### "):
            fields["subtitle"] = stripped[4:].strip()
        else:
            m = re.match(r"\*\*([^*]+):\*\*\s*(.*)", stripped)
            if m:
                key = m.group(1).strip().lower()
                value = m.group(2).strip()
                if "coverage" in key:
                    fields["coverage"] = value
                elif "generated" in key:
                    fields["generated"] = value
            elif stripped.startswith("**") and stripped.endswith("**") and "holdings" in stripped.lower():
                fields["summary"] = stripped.strip("*").strip()
    remaining = "\n".join(lines[body_start:]).lstrip()
    return fields, remaining


def _render_cover_html(fields: dict) -> str:
    """Render the cover-page HTML block. Styled via the 'cover' named @page."""
    esc = html_escape_mod.escape
    summary_html = (
        f'<div class="cover-summary">{esc(fields["summary"])}</div>'
        if fields.get("summary") else ""
    )
    coverage_html = (
        f'<div class="cover-meta-row"><span class="cover-meta-label">Coverage Period</span>'
        f'<span class="cover-meta-value">{esc(fields["coverage"])}</span></div>'
        if fields.get("coverage") else ""
    )
    generated_html = (
        f'<div class="cover-meta-row"><span class="cover-meta-label">Generated</span>'
        f'<span class="cover-meta-value">{esc(fields["generated"])}</span></div>'
        if fields.get("generated") else ""
    )
    return f"""<section class="cover">
  <div class="cover-inner">
    <div class="cover-top">
      <div class="cover-eyebrow">{esc(fields.get('subtitle', ''))}</div>
      <h1 class="cover-title">{esc(fields.get('title', ''))}</h1>
      {summary_html}
    </div>
    <div class="cover-meta">
      {coverage_html}
      {generated_html}
    </div>
    <div class="cover-confidential">CONFIDENTIAL</div>
  </div>
</section>"""


_PDF_STYLE_TEMPLATE = """
  @page {
    size: letter;
    margin: 1in 0.75in 0.9in 0.75in;
    @top-right {
      content: "__ORG_NAME__  |  Confidential";
      font-family: 'Helvetica Neue', Arial, sans-serif;
      font-size: 9pt;
      color: #666;
      padding-bottom: 6pt;
      border-bottom: 0.5pt solid #d0d4da;
    }
    @bottom-left {
      content: "Confidential";
      font-family: 'Helvetica Neue', Arial, sans-serif;
      font-size: 9pt;
      color: #666;
    }
    @bottom-right {
      content: "Page " counter(page) " of " counter(pages);
      font-family: 'Helvetica Neue', Arial, sans-serif;
      font-size: 9pt;
      color: #666;
    }
  }
  @page cover {
    margin: 0;
    @top-right { content: normal; }
    @bottom-left { content: normal; }
    @bottom-right { content: normal; }
  }
  body {
    font-family: 'Helvetica Neue', Arial, sans-serif;
    font-size: 11.5pt;
    line-height: 1.5;
    color: #1a1a1a;
  }
  h1 { margin-top: 24px; margin-bottom: 10px; font-size: 16pt; }
  h2 { margin-top: 20px; margin-bottom: 8px; font-size: 13.5pt; }
  h3 { margin-top: 14px; margin-bottom: 6px; font-size: 12pt; }
  p { margin: 6px 0; }
  ul { margin: 4px 0; }
  li { margin-bottom: 3px; }
  a { color: #2a5a8c; text-decoration: none; }

  /* Cover page */
  section.cover {
    page: cover;
    page-break-after: always;
    height: 100vh;
    margin: 0;
    padding: 0;
    background: linear-gradient(135deg, #14314f 0%, #2a5a8c 100%);
    color: #ffffff;
    display: flex;
    align-items: stretch;
  }
  .cover-inner {
    flex: 1 1 auto;
    padding: 1.25in 0.9in;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .cover-top {
    margin-top: 0.3in;
  }
  .cover-eyebrow {
    font-size: 12pt;
    letter-spacing: 4pt;
    text-transform: uppercase;
    color: #b8c8db;
    margin-bottom: 18pt;
  }
  .cover-title {
    font-size: 34pt;
    font-weight: 600;
    line-height: 1.15;
    color: #ffffff;
    margin: 0 0 22pt 0;
    max-width: 6.3in;
  }
  .cover-summary {
    font-size: 13pt;
    color: #e5edf7;
    max-width: 6.0in;
    line-height: 1.45;
  }
  .cover-meta {
    font-size: 11pt;
    color: #dce6f2;
    border-top: 0.5pt solid rgba(255,255,255,0.3);
    padding-top: 14pt;
    margin-top: 18pt;
  }
  .cover-meta-row { margin: 4pt 0; }
  .cover-meta-label {
    display: inline-block;
    width: 1.6in;
    letter-spacing: 1.5pt;
    text-transform: uppercase;
    font-size: 9pt;
    color: #a9bdd5;
  }
  .cover-meta-value {
    color: #ffffff;
    font-size: 11pt;
  }
  .cover-confidential {
    align-self: flex-end;
    font-size: 10pt;
    letter-spacing: 5pt;
    color: #c8d4e5;
    text-transform: uppercase;
    border: 0.5pt solid #c8d4e5;
    padding: 6pt 14pt;
    margin-top: 18pt;
  }
"""

_PDF_STYLE = _PDF_STYLE_TEMPLATE.replace("__ORG_NAME__", ORG_NAME)


def markdown_to_pdf(markdown_text: str, include_cover: bool = True) -> bytes:
    """Convert markdown to PDF bytes via HTML intermediate.

    If include_cover, the first title/subtitle/metadata block is pulled out
    of the markdown and rendered as a branded cover page, and every other
    page gets running 'Confidential' footers and page numbers.
    """
    if include_cover:
        fields, body_md = _extract_cover_fields(markdown_text)
        cover_html = _render_cover_html(fields)
        body_html = markdown_to_html(body_md)
    else:
        cover_html = ""
        body_html = markdown_to_html(markdown_text)

    full_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>{_PDF_STYLE}</style>
</head>
<body>
{cover_html}
{body_html}
</body>
</html>"""
    return HTML(string=full_html).write_pdf()


def save_pdfs(
    exec_summary: str,
    team_memo: str,
    output_dir: str,
    run_report_pdf: bytes | None = None,
) -> tuple[str, str]:
    """Generate PDFs and save to output_dir. Returns (exec_path, team_path)."""
    os.makedirs(output_dir, exist_ok=True)
    date_str = datetime.now().strftime("%Y-%m-%d")

    exec_path = os.path.join(output_dir, f"executive_summary_{date_str}.pdf")
    team_path = os.path.join(output_dir, f"team_memo_{date_str}.pdf")

    exec_pdf = markdown_to_pdf(exec_summary)
    with open(exec_path, "wb") as f:
        f.write(exec_pdf)
    log.info("Executive summary PDF: %s (%d KB)", exec_path, len(exec_pdf) // 1024)

    team_pdf = markdown_to_pdf(team_memo)
    with open(team_path, "wb") as f:
        f.write(team_pdf)
    log.info("Team memo PDF: %s (%d KB)", team_path, len(team_pdf) // 1024)

    if run_report_pdf:
        report_path = os.path.join(output_dir, f"pipeline_report_{date_str}.pdf")
        with open(report_path, "wb") as f:
            f.write(run_report_pdf)
        log.info("Pipeline report PDF: %s (%d KB)", report_path, len(run_report_pdf) // 1024)

    return exec_path, team_path


# ---------------------------------------------------------------------------
# Email delivery via Outlook SMTP
# ---------------------------------------------------------------------------
def send_memos(
    exec_summary: str,
    team_memo: str,
    smtp_password: str,
    from_email: str,
    recipients: list[str],
    run_report_pdf: bytes | None = None,
):
    """
    Send a single email with memos (and optional performance report) as PDF attachments.
    """
    today = datetime.now()
    date_display = today.strftime("%B %d, %Y")

    # Generate PDFs
    log.info("Generating PDF attachments...")
    exec_pdf = markdown_to_pdf(exec_summary)
    team_pdf = markdown_to_pdf(team_memo)

    # Build MIME message
    msg = MIMEMultipart()
    msg["From"] = from_email
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = f"Weekly Portfolio Intelligence \u2014 {date_display}"

    body_html = (
        '<div style="font-family: Helvetica Neue, Arial, sans-serif; '
        'color: #1a1a1a; font-size: 14px; line-height: 1.6; padding: 20px;">'
        f"<p>Attached: Weekly Portfolio Intelligence for the period ending {date_display}.</p>"
        "<ul>"
        "<li><strong>Executive Summary</strong> \u2014 principal-level overview</li>"
        "<li><strong>Investment Team Memo</strong> \u2014 full analysis with action items</li>"
    )
    if run_report_pdf:
        body_html += "<li><strong>Pipeline Report</strong> \u2014 run performance and cost dashboard</li>"
    body_html += (
        "</ul>"
        "<p style='color: #6b7280; font-size: 12px; margin-top: 20px;'>"
        f"Generated by {ORG_NAME} portfolio intelligence pipeline.</p>"
        "</div>"
    )
    msg.attach(MIMEText(body_html, "html"))

    # Attach PDFs
    date_clean = date_display.replace(" ", "_").replace(",", "")
    attachments = [
        (exec_pdf, f"Executive_Summary_{date_clean}.pdf"),
        (team_pdf, f"Team_Memo_{date_clean}.pdf"),
    ]
    if run_report_pdf:
        attachments.append((run_report_pdf, f"Pipeline_Report_{date_clean}.pdf"))

    for pdf_bytes, name in attachments:
        attachment = MIMEApplication(pdf_bytes, _subtype="pdf")
        attachment.add_header("Content-Disposition", "attachment", filename=name)
        msg.attach(attachment)

    # Send via SMTP with retry on transient errors
    smtp_username = os.environ.get("SMTP_USERNAME", from_email)
    log.info("Connecting to %s:%d as %s...", SMTP_HOST, SMTP_PORT, smtp_username)

    refused: dict = {}
    for attempt in range(1, SMTP_MAX_ATTEMPTS + 1):
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
                server.starttls()
                server.login(smtp_username, smtp_password)
                refused = server.sendmail(from_email, recipients, msg.as_string())
            break
        except smtplib.SMTPServerDisconnected as e:
            if attempt >= SMTP_MAX_ATTEMPTS:
                raise
            log.warning(
                "SMTP disconnected (attempt %d/%d); retrying: %s",
                attempt, SMTP_MAX_ATTEMPTS, e,
            )
        except smtplib.SMTPResponseException as e:
            # SMTPConnectError and other response-bearing errors. Retry only on 4xx transient codes.
            if e.smtp_code and 400 <= e.smtp_code < 500 and attempt < SMTP_MAX_ATTEMPTS:
                log.warning(
                    "Transient SMTP %d (attempt %d/%d); retrying: %s",
                    e.smtp_code, attempt, SMTP_MAX_ATTEMPTS, e.smtp_error,
                )
            else:
                raise
        time.sleep(SMTP_RETRY_BACKOFF)

    if refused:
        for addr, (code, resp) in refused.items():
            log.error("Recipient refused by SMTP server: %s (%s %s)", addr, code, resp)
        raise RuntimeError(
            f"SMTP refused {len(refused)} of {len(recipients)} recipient(s): "
            f"{sorted(refused.keys())}"
        )

    log.info(
        "Delivered to %s: exec PDF %d KB, team PDF %d KB",
        ", ".join(recipients),
        len(exec_pdf) // 1024,
        len(team_pdf) // 1024,
    )


# ---------------------------------------------------------------------------
# Archival
# ---------------------------------------------------------------------------
def archive_memos(
    exec_summary: str,
    team_memo: str,
    archive_dir: str,
    run_report_pdf: bytes | None = None,
):
    """Archive memos as timestamped markdown + PDFs."""
    os.makedirs(archive_dir, exist_ok=True)
    date_str = datetime.now().strftime("%Y-%m-%d")

    # Markdown archives
    team_md_path = os.path.join(archive_dir, f"memo_{date_str}.md")
    exec_md_path = os.path.join(archive_dir, f"executive_summary_{date_str}.md")
    with open(team_md_path, "w", encoding="utf-8") as f:
        f.write(team_memo)
    with open(exec_md_path, "w", encoding="utf-8") as f:
        f.write(exec_summary)

    # PDF archives
    save_pdfs(exec_summary, team_memo, archive_dir, run_report_pdf=run_report_pdf)

    log.info("Archived to %s (markdown + PDF)", archive_dir)
