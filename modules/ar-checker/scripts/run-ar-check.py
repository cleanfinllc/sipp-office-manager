"""
run_ar_check.py — Master orchestrator for the AR Checker pipeline.

By default runs against the last 3 complete calendar months and emails a
summary report to the configured notification email (sent immediately).

Steps:
  1. scan_ppa   — extract invoice data from PPA billing PDFs
  2. scan_qbo   — pull deposit transactions from QuickBooks Online
     (or scan_bank — parse bank statement PDFs, if --use-pdf-bank is set)
  3. match_ar   — reconcile invoices to deposits (4-phase)
  4. report     — generate Excel AR report

Usage:
    python scripts\run_ar_check.py                        # last 3 months (default)
    python scripts\run_ar_check.py --months 6             # last 6 months
    python scripts\run_ar_check.py --year 2026            # specific year (all months)
    python scripts\run_ar_check.py --llc "Example Project Co"

    # Step selectors
    python scripts\run_ar_check.py --ppa-only
    python scripts\run_ar_check.py --qbo-only
    python scripts\run_ar_check.py --match-only
    python scripts\run_ar_check.py --report-only

    # Re-processing
    python scripts\run_ar_check.py --rescan               # re-parse all PDFs
    python scripts\run_ar_check.py --rematch              # redo all AR matching
    python scripts\run_ar_check.py --rescan --rematch     # full clean run

    # Email
    python scripts\run_ar_check.py --no-email             # skip emailing results
    python scripts\run_ar_check.py --draft                # save as Gmail draft instead of sending

    # Custom report
    python scripts\\run_ar_check.py --output reports\\AR_custom.xlsx

    # Bank PDF fallback (if QBO not configured)
    python scripts\run_ar_check.py --use-pdf-bank
"""

import argparse
import io
import json
import sys
import time
import traceback

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from datetime import datetime, date
from pathlib import Path

SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
from core.email_subject import internal_subject
CONFIG_PATH = module_config_path("ar-checker", "ar-config.json")

# No credential constants here: mail auth (token path, scopes, consent) belongs
# to get_mail_provider(purpose="ar"). The CREDENTIALS_FILE / TOKEN_FILE / SCOPES
# trio this replaced had already stopped being read by anything (W9.4).

# Load company config for branding and email addresses
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
try:
    from core.config_loader import get_config
    _company = get_config("company-profile")
    FROM_EMAIL   = _company.get("admin_email", "")
    from core.mail_recipients import internal_report_to
    NOTIFY_EMAIL = internal_report_to(_company)
    COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
except Exception:
    FROM_EMAIL   = ""
    NOTIFY_EMAIL = ""
    COMPANY_NAME = "Office Manager"

# ---------------------------------------------------------------------------
# Utility: compute default month window
# ---------------------------------------------------------------------------

def last_n_months(n: int) -> tuple[list[int], int, int, int, int]:
    """
    Return (years_list, start_month, start_year, end_month, end_year)
    for the last N complete calendar months before today.
    Example: today = May 4 2026, n=3 -> Feb/Mar/Apr 2026
    """
    today = date.today()
    # Last complete month = month before today's month
    end_month = today.month - 1 if today.month > 1 else 12
    end_year  = today.year if today.month > 1 else today.year - 1

    months = []
    m, y = end_month, end_year
    for _ in range(n):
        months.append((m, y))
        m -= 1
        if m == 0:
            m = 12
            y -= 1

    months.reverse()  # chronological order
    start_month, start_year = months[0]
    years = sorted(set(y for _, y in months))
    return years, start_month, start_year, end_month, end_year

def month_label(m: int, y: int) -> str:
    names = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    return f"{names[m-1]} {y}"

# ---------------------------------------------------------------------------
# Output capture
# ---------------------------------------------------------------------------

class Tee(io.StringIO):
    """Write to the StringIO buffer, the primary stream (console), and optional secondaries."""
    def __init__(self, primary, *secondaries):
        super().__init__()
        self._primary    = primary
        self._secondaries = secondaries

    def write(self, s):
        super().write(s)
        self._primary.write(s)          # propagate errors — console must work
        self._primary.flush()
        for stream in self._secondaries:
            try:
                stream.write(s)
                stream.flush()
            except Exception:
                pass                    # log-file errors are non-fatal
        return len(s)

    def flush(self):
        super().flush()
        try:
            self._primary.flush()
        except Exception:
            pass
        for stream in self._secondaries:
            try:
                stream.flush()
            except Exception:
                pass

# ---------------------------------------------------------------------------
# Gmail helpers (same pattern as Monthly Invoicing)
# ---------------------------------------------------------------------------

def get_mail_client():
    """Build the AR mail provider (backlog W9.4 — no raw Gmail service).

    ``config/tenant.json -> mail_provider`` selects the backend; purpose="ar"
    resolves the AR mailbox. Mirrors the old get_email_client token lookup:
    per-purpose token then the shared credentials file.
    """
    from core.providers.mail import get_mail_provider
    try:
        return get_mail_provider(purpose="ar")
    except Exception as e:
        print(f"WARNING: Email client init failed: {e}")
        return None

def _attachment_from_path(report_path: Path | None) -> list | None:
    """Wrap the Excel report as a MailAttachment, if present."""
    if not report_path or not Path(report_path).exists():
        return None
    from core.providers.mail.base import MailAttachment
    return [MailAttachment(
        filename=Path(report_path).name,
        content=Path(report_path).read_bytes(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )]

# ---------------------------------------------------------------------------
# HTML email builder
# ---------------------------------------------------------------------------

def fetch_llc_summary(conn, scan_years, month_filter: str, params: list):
    """Per-LLC match counts and dollar buckets for the email."""
    return conn.execute(f"""
        SELECT
            i.project_co,
            COUNT(*) as total,
            -- 'manual' is a settled invoice too (hand-entered reconciliation),
            -- so it belongs in the paid bucket alongside matched/split/consolidated.
            SUM(CASE WHEN m.match_status IN ('matched','split','consolidated','manual') THEN 1 ELSE 0 END) as matched,
            SUM(CASE WHEN m.match_status = 'partial'  THEN 1 ELSE 0 END) as partial,
            SUM(CASE WHEN m.match_status = 'unmatched' THEN 1 ELSE 0 END) as unmatched,
            SUM(CASE WHEN m.match_status = 'manual'   THEN 1 ELSE 0 END) as manual,
            SUM(i.total_amount) as total_billed,
            -- Cash actually applied, not the invoice face value: a 'partial' is by
            -- definition NOT fully collected, and counting it at face overstated
            -- collections. Allocations also avoid double-counting a consolidated
            -- deposit across the invoices it covers.
            SUM(CASE WHEN m.match_status IN ('matched','split','consolidated','manual')
                     THEN (SELECT COALESCE(SUM(l.allocation_amount), 0)
                             FROM deposit_invoice_links l WHERE l.invoice_id = i.id)
                     ELSE 0 END) as collected,
            -- Open AR = unmatched invoices in full + the SHORTFALL of each
            -- partial (invoice minus the deposit that nearly covered it). A
            -- partial is not collected and was previously in neither number.
            SUM(CASE WHEN m.match_status = 'unmatched' THEN i.total_amount
                     WHEN m.match_status = 'partial'
                          THEN CASE WHEN i.total_amount > COALESCE(d.amount, 0)
                                    THEN i.total_amount - COALESCE(d.amount, 0)
                                    ELSE 0 END
                     ELSE 0 END) as open_ar
        FROM ppa_invoices i
        LEFT JOIN ar_matches m ON m.invoice_id = i.id
        LEFT JOIN bank_deposits d ON d.id = m.deposit_id
        WHERE i.invoice_year IN ({",".join("?" * len(scan_years))})
          AND i.total_amount IS NOT NULL
        {month_filter}
        GROUP BY i.project_co
        ORDER BY i.project_co
    """, list(scan_years) + params).fetchall()


def build_html_email(
    cfg: dict,
    conn,
    results: dict,
    window_label: str,
    scan_years: set,
    start_month: int,
    start_year: int,
    end_month: int,
    end_year: int,
    run_log: str,
    report_path: Path | None,
    elapsed: float,
) -> str:
    """Build a nicely formatted HTML summary email."""

    run_time = datetime.now().strftime("%B %d, %Y at %I:%M %p")

    # ── Per-LLC match summary from DB ──────────────────────────────────────
    # Build month filter for the display window
    month_conditions = []
    params = []
    m, y = start_month, start_year
    while (y, m) <= (end_year, end_month):
        month_conditions.append("(i.invoice_year=? AND i.invoice_month=?)")
        params += [y, m]
        m += 1
        if m > 12:
            m = 1
            y += 1

    month_filter = "AND (" + " OR ".join(month_conditions) + ")" if month_conditions else ""

    llc_rows = fetch_llc_summary(conn, scan_years, month_filter, params)

    # ── Portfolio totals ──────────────────────────────────────────────────
    tot_invoices  = sum(r["total"]       for r in llc_rows)
    tot_matched   = sum(r["matched"]     for r in llc_rows)
    tot_partial   = sum(r["partial"]     for r in llc_rows)
    tot_unmatched = sum(r["unmatched"]   for r in llc_rows)
    tot_billed    = sum(r["total_billed"] or 0 for r in llc_rows)
    tot_open      = sum(r["open_ar"]     or 0 for r in llc_rows)

    # Collected share: a partial is NOT collected, so it is not in this figure.
    match_pct = round(100 * tot_matched / tot_invoices, 1) if tot_invoices else 0

    # ── Unmatched invoice detail (amount known only) ─────────────────────
    unmatched_rows = conn.execute(f"""
        SELECT i.project_co, i.invoice_month, i.invoice_year,
               i.total_amount, i.customer,
               (CURRENT_DATE - (make_date(i.invoice_year, i.invoice_month, 1)
                   + INTERVAL '1 month' - INTERVAL '1 day')::date) AS age_days
        FROM ppa_invoices i
        JOIN ar_matches m ON m.invoice_id = i.id
        WHERE m.match_status = 'unmatched'
          AND i.total_amount IS NOT NULL
          AND i.invoice_year IN ({",".join("?" * len(scan_years))})
          {month_filter}
        ORDER BY i.invoice_year, i.invoice_month, i.project_co
    """, list(scan_years) + params).fetchall()

    # ── Parse-failed invoices (separate list — need manual review) ────────
    parse_failed_rows = conn.execute(f"""
        SELECT i.project_co, i.invoice_month, i.invoice_year,
               i.parse_notes, i.pdf_path
        FROM ppa_invoices i
        JOIN ar_matches m ON m.invoice_id = i.id
        WHERE m.match_status = 'unmatched'
          AND i.total_amount IS NULL
          AND i.invoice_year IN ({",".join("?" * len(scan_years))})
          {month_filter}
        ORDER BY i.invoice_year, i.invoice_month, i.project_co
    """, list(scan_years) + params).fetchall()

    # ── CSS ──────────────────────────────────────────────────────────────
    styles = """
    <style>
      body { font-family: 'Segoe UI', Arial, sans-serif; font-size: 14px;
             color: #1a1a2e; background: #f8f9fa; margin: 0; padding: 0; }
      .wrapper { max-width: 860px; margin: 24px auto; background: white;
                 border-radius: 10px; box-shadow: 0 2px 12px rgba(0,0,0,.08);
                 overflow: hidden; }
      .header { background: linear-gradient(135deg, #1a1a2e 0%, #16213e 60%, #0f3460 100%);
                color: white; padding: 28px 36px; }
      .header h1 { margin: 0 0 6px; font-size: 22px; font-weight: 700; letter-spacing: .5px; }
      .header p  { margin: 0; font-size: 13px; opacity: .8; }
      .body { padding: 28px 36px; }
      .kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px;
                  margin-bottom: 28px; }
      .kpi { background: #f4f6f9; border-radius: 8px; padding: 16px 18px;
             text-align: center; border-top: 3px solid #e0e0e0; }
      .kpi.green  { border-color: #27ae60; }
      .kpi.yellow { border-color: #f39c12; }
      .kpi.red    { border-color: #e74c3c; }
      .kpi.blue   { border-color: #2980b9; }
      .kpi .val   { font-size: 26px; font-weight: 700; margin: 4px 0; }
      .kpi .lbl   { font-size: 11px; text-transform: uppercase; letter-spacing: .7px;
                    color: #666; }
      h2 { font-size: 15px; font-weight: 600; color: #1a1a2e;
           border-bottom: 2px solid #e8ecf0; padding-bottom: 8px; margin: 28px 0 14px; }
      table { width: 100%; border-collapse: collapse; font-size: 13px; }
      th { background: #1a1a2e; color: white; padding: 9px 12px;
           text-align: left; font-weight: 600; font-size: 12px; letter-spacing: .4px; }
      td { padding: 8px 12px; border-bottom: 1px solid #f0f0f0; }
      tr:last-child td { border-bottom: none; }
      tr:nth-child(even) td { background: #fafbfc; }
      .badge { display: inline-block; padding: 2px 10px; border-radius: 12px;
               font-size: 11px; font-weight: 600; letter-spacing: .4px; }
      .badge-green  { background: #d5f5e3; color: #1e8449; }
      .badge-yellow { background: #fef9e7; color: #b7770d; }
      .badge-red    { background: #fdecea; color: #c0392b; }
      .badge-blue   { background: #d6eaf8; color: #1a5276; }
      .amount { text-align: right; font-family: 'Courier New', monospace; font-size: 12px; }
      .pct-bar-wrap { background: #e8ecf0; border-radius: 6px; height: 7px;
                      min-width: 80px; overflow: hidden; display: inline-block;
                      vertical-align: middle; margin-left: 8px; }
      .pct-bar { height: 100%; border-radius: 6px; }
      .footer { background: #f4f6f9; padding: 16px 36px; font-size: 12px; color: #888;
                border-top: 1px solid #e8ecf0; }
      .log-box { background: #1a1a2e; color: #a8d8a8; font-family: 'Courier New', monospace;
                 font-size: 11px; padding: 16px; border-radius: 6px; white-space: pre-wrap;
                 overflow-x: auto; max-height: 400px; overflow-y: auto; line-height: 1.5; }
      .section-note { color: #888; font-size: 12px; font-style: italic; margin: -8px 0 14px; }
    </style>
    """

    # ── KPI cards ────────────────────────────────────────────────────────
    def fmt_usd(v):
        if v is None: return "—"
        return f"${v:,.0f}"

    kpi_html = f"""
    <div class="kpi-grid">
      <div class="kpi green">
        <div class="lbl">Matched</div>
        <div class="val" style="color:#27ae60">{tot_matched}</div>
        <div class="lbl">of {tot_invoices} invoices</div>
      </div>
      <div class="kpi yellow">
        <div class="lbl">Partial Match</div>
        <div class="val" style="color:#f39c12">{tot_partial}</div>
        <div class="lbl">needs review</div>
      </div>
      <div class="kpi red">
        <div class="lbl">Unmatched</div>
        <div class="val" style="color:#e74c3c">{tot_unmatched}</div>
        <div class="lbl">open AR</div>
      </div>
      <div class="kpi blue">
        <div class="lbl">Open AR Balance</div>
        <div class="val" style="color:#2980b9; font-size:20px">{fmt_usd(tot_open)}</div>
        <div class="lbl">of {fmt_usd(tot_billed)} billed</div>
      </div>
    </div>
    """

    # ── LLC summary table ─────────────────────────────────────────────────
    mnames = ["","Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

    def status_badge(n, style):
        if n == 0: return '<span style="color:#ccc">—</span>'
        return f'<span class="badge badge-{style}">{n}</span>'

    def pct_bar(n, total, color):
        if not total: return ""
        pct = round(100 * n / total)
        return (f'<div class="pct-bar-wrap">'
                f'<div class="pct-bar" style="width:{pct}%;background:{color}"></div>'
                f'</div>')

    llc_table_rows = ""
    for r in llc_rows:
        matched_pct = round(100 * r["matched"] / r["total"]) if r["total"] else 0
        color = "#27ae60" if matched_pct == 100 else ("#f39c12" if matched_pct >= 75 else "#e74c3c")
        llc_table_rows += f"""
        <tr>
          <td><b>{r['project_co']}</b></td>
          <td style="text-align:center">{r['total']}</td>
          <td style="text-align:center">{status_badge(r['matched'],'green')}</td>
          <td style="text-align:center">{status_badge(r['partial'],'yellow')}</td>
          <td style="text-align:center">{status_badge(r['unmatched'],'red')}</td>
          <td class="amount">{fmt_usd(r['total_billed'])}</td>
          <td class="amount" style="color:#e74c3c">{fmt_usd(r['open_ar'])}</td>
          <td style="text-align:center; white-space:nowrap">
            {matched_pct}% {pct_bar(r['matched'], r['total'], color)}
          </td>
        </tr>"""

    llc_table = f"""
    <table>
      <thead>
        <tr>
          <th>LLC</th>
          <th style="text-align:center">Invoices</th>
          <th style="text-align:center">&#10003; Matched</th>
          <th style="text-align:center">&#9654; Partial</th>
          <th style="text-align:center">&#10007; Open</th>
          <th style="text-align:right">Billed</th>
          <th style="text-align:right">Open AR</th>
          <th style="text-align:center">Match Rate</th>
        </tr>
      </thead>
      <tbody>
        {llc_table_rows}
        <tr style="font-weight:700; background:#f4f6f9">
          <td>PORTFOLIO TOTAL</td>
          <td style="text-align:center">{tot_invoices}</td>
          <td style="text-align:center">{tot_matched}</td>
          <td style="text-align:center">{tot_partial}</td>
          <td style="text-align:center">{tot_unmatched}</td>
          <td class="amount">{fmt_usd(tot_billed)}</td>
          <td class="amount" style="color:#e74c3c">{fmt_usd(tot_open)}</td>
          <td style="text-align:center">{match_pct}%</td>
        </tr>
      </tbody>
    </table>
    """

    # ── Unmatched detail ─────────────────────────────────────────────────
    unmatched_html = ""
    if unmatched_rows:
        rows_html = ""
        for r in unmatched_rows:
            age = int(r["age_days"] or 0)
            age_color = "#e74c3c" if age > 60 else ("#f39c12" if age > 30 else "#888")
            rows_html += f"""
            <tr>
              <td>{r['project_co']}</td>
              <td>{mnames[r['invoice_month']]} {r['invoice_year']}</td>
              <td>{r['customer'] or '—'}</td>
              <td class="amount">{fmt_usd(r['total_amount'])}</td>
              <td style="color:{age_color}; text-align:center">{age}d ago</td>
            </tr>"""
        unmatched_html = f"""
        <h2>&#10007; Unmatched Invoices — Action Required</h2>
        <p class="section-note">These invoices have no matching bank deposit in the payment window.</p>
        <table>
          <thead>
            <tr>
              <th>LLC</th><th>Invoice Month</th><th>Customer</th>
              <th style="text-align:right">Amount</th><th style="text-align:center">Age</th>
            </tr>
          </thead>
          <tbody>{rows_html}</tbody>
        </table>
        """
    else:
        unmatched_html = """
        <h2>&#10003; Unmatched Invoices</h2>
        <p style="color:#27ae60; font-weight:600">
          No unmatched invoices in the window (partial matches, if any, are listed above and still count toward Open AR).
        </p>"""

    # ── Parse-failed invoices ─────────────────────────────────────────────
    parse_failed_html = ""
    if parse_failed_rows:
        pf_rows_html = ""
        for r in parse_failed_rows:
            fname = r['pdf_path'].split("\\")[-1] if r['pdf_path'] else "unknown"
            pf_rows_html += f"""
            <tr>
              <td>{r['project_co']}</td>
              <td>{mnames[r['invoice_month']]} {r['invoice_year']}</td>
              <td style="color:#888">{fname}</td>
              <td style="color:#888">{r['parse_notes'] or 'amount not found'}</td>
            </tr>"""
        parse_failed_html = f"""
        <h2>&#9888; PDF Parse Failures — Manual Review Needed</h2>
        <p class="section-note">These invoice PDFs could not be parsed. Verify manually and re-scan or enter amounts directly.</p>
        <table>
          <thead>
            <tr><th>LLC</th><th>Invoice Month</th><th>File</th><th>Issue</th></tr>
          </thead>
          <tbody>{pf_rows_html}</tbody>
        </table>"""

    # ── Pipeline run log ─────────────────────────────────────────────────
    # Truncate log if very long; keep head + tail
    log_lines = run_log.splitlines()
    if len(log_lines) > 120:
        log_display = "\n".join(log_lines[:60]) + "\n\n... [truncated] ...\n\n" + "\n".join(log_lines[-40:])
    else:
        log_display = run_log

    import html as html_lib
    log_escaped = html_lib.escape(log_display)

    # ── Pipeline step summary ─────────────────────────────────────────────
    steps_html = ""
    step_map = [
        ("ppa",    "Step 1 — PPA Invoice Scan",     "{inserted} invoices, {errors} errors"),
        ("qbo",    "Step 2 — QBO Deposit Scan",     "{inserted} deposits, {errors} errors"),
        ("bank",   "Step 2 — Bank PDF Scan",        "{inserted} deposits, {errors} errors"),
        ("match",  "Step 3 — AR Matching",          "{matched} matched | {partial} partial | {unmatched} unmatched"),
        ("report", "Step 4 — Excel Report",         "Generated"),
    ]
    for key, label, tmpl in step_map:
        if key not in results:
            continue
        r = results[key]
        detail = tmpl.format(**r) if isinstance(r, dict) else str(r)
        ok = (isinstance(r, dict) and r.get("errors", 0) == 0) or key in ("match", "report")
        icon = "&#10003;" if ok else "&#9888;"
        color = "#27ae60" if ok else "#f39c12"
        steps_html += (f'<div style="margin:6px 0">'
                       f'<span style="color:{color}; font-weight:700">{icon} {label}</span>'
                       f' &nbsp; <span style="color:#555">{detail}</span></div>')

    report_note = ""
    if report_path and Path(report_path).exists():
        report_note = f'<p style="margin:0; color:#2980b9">&#128206; Excel report attached: <b>{Path(report_path).name}</b></p>'

    # ── Assemble ──────────────────────────────────────────────────────────
    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8">{styles}</head>
<body>
<div class="wrapper">

  <div class="header">
    <h1>&#9729; {COMPANY_NAME} — AR Checker Report</h1>
    <p>Window: <b>{window_label}</b> &nbsp;|&nbsp;
       Run: {run_time} &nbsp;|&nbsp;
       Duration: {elapsed:.1f}s &nbsp;|&nbsp;
       Match rate: <b>{match_pct}%</b></p>
  </div>

  <div class="body">

    {kpi_html}

    <h2>Portfolio Summary — {window_label}</h2>
    {llc_table}

    {unmatched_html}

    {parse_failed_html}

    <h2>Pipeline Run</h2>
    {steps_html}
    {report_note}

    <h2>Run Log</h2>
    <div class="log-box">{log_escaped}</div>

  </div>

  <div class="footer">
    {COMPANY_NAME} &nbsp;|&nbsp; AR Checker v2 &nbsp;|&nbsp;
    Generated {run_time} &nbsp;|&nbsp;
    <a href="mailto:{NOTIFY_EMAIL}">{NOTIFY_EMAIL}</a>
  </div>

</div>
</body>
</html>"""
    return html

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

class DryRunConnection:
    """Wraps the AR connection so a dry run can read and write but never persist.

    ``--dry-run`` used to be printed and then ignored: ``--rematch`` deleted and
    rewrote every match, scans inserted rows, and the summary email went out.
    ``commit()`` here is a no-op (the transaction stays open, so later steps
    still see the earlier steps' uncommitted rows and the preview is faithful)
    and ``close()`` rolls everything back. Nothing is ever committed.
    """

    def __init__(self, conn):
        self._conn = conn
        self.commits_suppressed = 0

    def commit(self):
        self.commits_suppressed += 1

    def rollback(self):
        self._conn.rollback()

    def close(self):
        try:
            self._conn.rollback()
        finally:
            self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _exit_code(results: dict, had_error: bool, email_failed: bool = False) -> int:
    """0 = every step ran clean, 2 = ran but DEGRADED (a step raised or reported
    errors, or the summary email did not go out).

    ``had_error`` was set in eight places and only changed an email subject;
    ``main()`` had no ``sys.exit``, so every run -- QBO unreachable, matching
    crashed, report not generated -- exited 0 and was graded a success.
    """
    return 2 if (had_error or email_failed) else 0


def main():
    parser = argparse.ArgumentParser(
        description=f"{COMPANY_NAME} AR Checker — full pipeline with email summary"
    )

    # Window
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--months", type=int, default=3, metavar="N",
                       help="Run on last N complete months (default: 3)")
    group.add_argument("--year", type=int, nargs="+",
                       help="Limit to specific year(s) — overrides --months")

    # Filter
    parser.add_argument("--llc", type=str, help="Limit to a single LLC (exact name)")

    # Re-processing
    parser.add_argument("--rescan",  action="store_true", help="Re-parse all PPA PDFs")
    parser.add_argument("--rematch", action="store_true", help="Redo all AR matching")

    # Step selectors
    parser.add_argument("--ppa-only",    dest="ppa_only",    action="store_true")
    parser.add_argument("--qbo-only",    dest="qbo_only",    action="store_true")
    parser.add_argument("--bank-only",   dest="bank_only",   action="store_true")
    parser.add_argument("--match-only",  dest="match_only",  action="store_true")
    parser.add_argument("--report-only", dest="report_only", action="store_true")

    # Bank source
    parser.add_argument("--use-pdf-bank", dest="use_pdf_bank", action="store_true",
                        help="Use bank PDF scanner instead of QBO API (fallback)")

    # QBO debug
    parser.add_argument("--list-accounts", dest="list_accounts", action="store_true",
                        help="List QBO bank accounts and exit")

    # Output
    parser.add_argument("--output", type=str, help="Custom output path for report .xlsx")

    # Dry run
    parser.add_argument("--dry-run", dest="dry_run", action="store_true",
                        help="Preview only — no DB writes, no email, no report file")

    # Email
    parser.add_argument("--no-email", dest="no_email", action="store_true",
                        help="Skip emailing results")
    parser.add_argument("--draft", action="store_true",
                        help="Save email as Gmail draft instead of sending immediately")

    args = parser.parse_args()

    if args.dry_run:
        print("[DRY RUN] Preview mode — no DB writes, no report file, no email.")
        args.no_email = True

    # ── Determine month window ────────────────────────────────────────────
    if args.year:
        scan_years   = set(args.year)
        start_month  = 1
        start_year   = min(args.year)
        end_month    = 12
        end_year     = max(args.year)
        window_label = " / ".join(str(y) for y in sorted(args.year))
    else:
        years_list, start_month, start_year, end_month, end_year = last_n_months(args.months)
        scan_years   = set(years_list)
        mnames = ["","Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
        window_label = (f"{mnames[start_month]} {start_year}"
                        f" – {mnames[end_month]} {end_year}"
                        f" (last {args.months} months)")

    # ── Determine steps ───────────────────────────────────────────────────
    any_specific = (args.ppa_only or args.qbo_only or args.bank_only
                    or args.match_only or args.report_only)
    run_ppa    = args.ppa_only    or not any_specific
    run_qbo    = (args.qbo_only   or not any_specific) and not args.use_pdf_bank
    run_bank   = (args.bank_only  or not any_specific) and args.use_pdf_bank
    run_match  = args.match_only  or not any_specific
    run_report = (args.report_only or not any_specific) and not args.dry_run

    # ── Capture all output (console + log file) ──────────────────────────
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_filename = log_dir / ("ar_check_" + datetime.now().strftime("%Y-%m-%d") + ".log")
    log_file = open(str(log_filename), "a", encoding="utf-8")

    real_stdout = sys.stdout
    tee = Tee(real_stdout, log_file)
    sys.stdout = tee
    print(f"Log: {log_filename}")

    cfg = json.loads(CONFIG_PATH.read_text())

    # Storage provider — GDriveFileStore (PPA billing PDFs live on Google Drive)
    # NOTE: PPA billing PDFs live on Google Drive, NOT in GCS.
    #       The auto-factory would pick GCSFileStore (because GCS_BUCKET is set),
    #       but that only has uploaded files.  For the AR checker we must use
    #       GDriveFileStore to navigate the configured base folder tree.
    _repo_root = PROJECT_DIR.parent.parent
    sys.path.insert(0, str(_repo_root))
    # Local-first resolution — reading config/storage.json directly would load the
    # tracked template, whose gdrive_base_folder is the literal "CHANGE_ME".
    from core.config_loader import get_config as _get_config
    _storage_cfg = _get_config("storage")

    import os as _os
    if (_os.getenv("K_SERVICE") or _os.getenv("K_JOB") or _os.getenv("CLOUD_RUN")
            or _os.getenv("CLOUD_PLATFORM")):
        # Cloud Run — use GDriveFileStore (PPA PDFs are in Google Drive)
        from core.providers.storage.gdrive import GDriveFileStore
        _tenant = _get_config("tenant")
        base_folder = _storage_cfg.get("gdrive_base_folder") or _tenant.get("gdrive_base_folder", "")
        base_folder_id = (_os.getenv("GDRIVE_BASE_FOLDER_ID")
                          or _storage_cfg.get("gdrive_base_folder_id")
                          or _tenant.get("gdrive_base_folder_id"))
        _store = GDriveFileStore(base_folder_name=base_folder, base_folder_id=base_folder_id or None)
    else:
        # Local — use factory (config/storage.json → GDriveFileStore)
        from core.providers.storage.factory import get_storage_provider as _get_store
        _store = _get_store(_storage_cfg)

    print("\n+----------------------------------------------------------+")
    print(f"|         {COMPANY_NAME} -- AR Checker Pipeline v2            |")
    print("+----------------------------------------------------------+")
    print(f"  Window  : {window_label}")
    print(f"  Years   : {sorted(scan_years)}")
    if args.llc:
        print(f"  LLC     : {args.llc}")
    print(f"  Started : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    source = "QBO API" if run_qbo else ("Bank PDFs" if run_bank else "(none)")
    print(f"  Deposits: {source}")
    print()

    from db_init import get_db
    db_path = PROJECT_DIR / cfg["db_path"]
    conn = get_db(str(db_path))
    if args.dry_run:
        conn = DryRunConnection(conn)

    t_start = time.time()
    results = {}
    had_error = False

    # ── Step 1: Scan PPA invoices ─────────────────────────────────────────
    if run_ppa:
        print("\n" + "=" * 60)
        print("  Step 1 -- Scan PPA Invoice PDFs")
        print("=" * 60)
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("scan_ppa", SCRIPT_DIR / "1-scan-ppa.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            class PpaArgs:
                year   = list(scan_years) if args.year else None
                llc    = args.llc
                rescan = args.rescan

            inserted, errors = mod.scan_ppa(cfg, conn, PpaArgs(), _store)
            results["ppa"] = {"inserted": inserted, "errors": errors}
            if errors:
                had_error = True
        except Exception as e:
            print(f"  [ERROR] PPA scan failed: {e}")
            traceback.print_exc()
            results["ppa"] = {"inserted": 0, "errors": 1}
            had_error = True

    # ── Step 2a: Scan QBO deposits ────────────────────────────────────────
    if run_qbo:
        print("\n" + "=" * 60)
        print("  Step 2 -- Pull Deposits from QuickBooks Online")
        print("=" * 60)
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("scan_qbo", SCRIPT_DIR / "2-scan-qbo.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            class QboArgs:
                year          = list(scan_years) if args.year else None
                llc           = args.llc
                rescan        = args.rescan
                list_accounts = args.list_accounts

            inserted, errors = mod.scan_qbo(cfg, conn, QboArgs())
            results["qbo"] = {"inserted": inserted, "errors": errors}
            if errors:
                had_error = True
        except Exception as e:
            print(f"  [ERROR] QBO scan failed: {e}")
            traceback.print_exc()
            results["qbo"] = {"inserted": 0, "errors": 1}
            had_error = True

    # ── Step 2b: Scan bank PDFs (fallback) ────────────────────────────────
    if run_bank:
        print("\n" + "=" * 60)
        print("  Step 2 -- Scan Bank Statement PDFs")
        print("=" * 60)
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("scan_bank", SCRIPT_DIR / "2-scan-bank.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            class BankArgs:
                year   = list(scan_years) if args.year else None
                llc    = args.llc
                rescan = args.rescan

            inserted, errors = mod.scan_bank(cfg, conn, BankArgs(), _store)
            results["bank"] = {"inserted": inserted, "errors": errors}
            if errors:
                had_error = True
        except Exception as e:
            print(f"  [ERROR] Bank scan failed: {e}")
            traceback.print_exc()
            results["bank"] = {"inserted": 0, "errors": 1}
            had_error = True

    # ── Step 3: Match invoices ────────────────────────────────────────────
    if run_match:
        print("\n" + "=" * 60)
        print("  Step 3 -- Match Invoices to Deposits")
        print("=" * 60)
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("match_ar", SCRIPT_DIR / "3-match-ar.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            class MatchArgs:
                year    = list(scan_years) if args.year else None
                llc     = args.llc
                rematch = args.rematch

            matched, partial, unmatched = mod.match_invoices(cfg, conn, MatchArgs())
            results["match"] = {"matched": matched, "partial": partial, "unmatched": unmatched}
        except Exception as e:
            print(f"  [ERROR] Matching failed: {e}")
            traceback.print_exc()
            results["match"] = {"matched": 0, "partial": 0, "unmatched": 0}
            had_error = True

    # ── Step 4: Generate report ───────────────────────────────────────────
    report_path = None
    if run_report:
        print("\n" + "=" * 60)
        print("  Step 4 -- Generate Excel Report")
        print("=" * 60)
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("report", SCRIPT_DIR / "4-report.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            today = datetime.now().strftime("%Y-%m-%d")
            if args.output:
                report_path = Path(args.output)
            else:
                reports_dir = PROJECT_DIR / cfg.get("reports_dir", "reports")
                reports_dir.mkdir(parents=True, exist_ok=True)
                report_path = reports_dir / f"AR_Report_{today}.xlsx"

            mod.generate_report(cfg, conn, report_path, scan_years)
            results["report"] = {"inserted": 1, "errors": 0, "path": str(report_path)}
            print(f"  Report saved: {report_path}")
        except Exception as e:
            print(f"  [ERROR] Report generation failed: {e}")
            traceback.print_exc()
            results["report"] = {"inserted": 0, "errors": 1}
            had_error = True

    elapsed = time.time() - t_start

    # ── Pipeline summary ──────────────────────────────────────────────────
    print("\n" + "=" * 60)
    print("  Pipeline Complete")
    print("=" * 60)
    print(f"  Total time : {elapsed:.1f}s")
    if "ppa"    in results: print(f"  PPA scan   : {results['ppa']['inserted']} invoices, {results['ppa']['errors']} errors")
    if "qbo"    in results: print(f"  QBO scan   : {results['qbo']['inserted']} deposits, {results['qbo']['errors']} errors")
    if "bank"   in results: print(f"  Bank scan  : {results['bank']['inserted']} deposits, {results['bank']['errors']} errors")
    if "match"  in results:
        m = results["match"]
        print(f"  Matching   : {m['matched']} matched | {m['partial']} partial | {m['unmatched']} unmatched")
    if report_path and Path(report_path).exists():
        print(f"  Report     : {report_path}")
    print()

    # Restore stdout before building email
    sys.stdout = real_stdout
    log_file.close()
    run_log = tee.getvalue()

    # ── Email ─────────────────────────────────────────────────────────────

    # ── Email ─────────────────────────────────────────────────────────────
    email_failed = False
    if not args.no_email:
        print("Building summary email...")
        try:
            html_body = build_html_email(
                cfg, conn, results, window_label, scan_years,
                start_month, start_year, end_month, end_year,
                run_log, report_path, elapsed,
            )

            today_str = datetime.now().strftime("%B %d, %Y")
            status_tag = " ⚠️ ERRORS" if had_error else ""
            subject = internal_subject(
                f"AR Checker — {window_label}{status_tag} — {today_str}")

            # The report HTML + Excel attachment are passed to the provider
            # directly (MailProvider send/draft build the multipart MIME); the
            # old raw-Gmail MIME assembly is removed (backlog W9.4).
            provider = get_mail_client()
            if provider:
                send_now = not args.draft
                # html_body is the HTML report; body is the plain fallback.
                plain_fallback = "AR Checker report — see attached Excel."
                if send_now:
                    msg_id = provider.send_message(
                        to=NOTIFY_EMAIL,
                        subject=subject,
                        body=plain_fallback,
                        html_body=html_body,
                        attachments=_attachment_from_path(report_path),
                        from_addr=FROM_EMAIL or None,
                    )
                    print(f"Email sent (ID: {msg_id})")
                    print(f"Subject: {subject}")
                else:
                    draft = provider.create_draft(
                        to=NOTIFY_EMAIL,
                        subject=subject,
                        body=plain_fallback,
                        html_body=html_body,
                        attachments=_attachment_from_path(report_path),
                        from_addr=FROM_EMAIL or None,
                    )
                    print(f"Draft saved (ID: {draft.draft_id})")
                    print(f"Subject: {subject}")
            else:
                print("Email skipped (mail not configured).")

        except Exception as e:
            email_failed = True
            print(f"WARNING: Email failed: {e}")
            traceback.print_exc()
    else:
        print("Email skipped (--no-email).")

    conn.close()

    rc = _exit_code(results, had_error, email_failed)
    if rc:
        from core.run_health import CONVENTION_NOTE
        why = []
        if had_error:
            why.append("a step failed")
        if email_failed:
            why.append("the summary email did not send")
        print(f"AR check finished DEGRADED (exit {rc}): {' and '.join(why)}.")
        print(CONVENTION_NOTE)
    return rc

if __name__ == "__main__":
    sys.exit(main())
