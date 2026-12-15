"""The PPA uptime "billing issue" flag, carried to where a human reads it.

``2-process-uptime-report.py`` flags a site when ANY day's uptime is below 10%:
the site was effectively down, so the metered energy may not be what the PPA
should bill. It is a notification — check that site's billing before the
invoice goes out — and nothing here adjusts or blocks an invoice.

The flag reached the step's own log and a sheet in the processed workbook, and
stopped there. The pipeline's summary and its status email are built from step
3's invoice-PDF checks, a different question, so the October 2026 run reported
"Billing flags: 0 (none)" and "Billing Checks Passed" for a month in which one
site sat at 0% for six days. This module reads step 2's metadata sidecar so both
readers state the uptime flag next to the PDF checks.
"""
from __future__ import annotations

import html
import json
from pathlib import Path


def read_uptime_billing_issues(processed_dir, month_str: str):
    """Sites with a day under the billing-issue threshold, from step 2's sidecar.

    Returns a list of ``{"site", "llc", "days": [(date, pct), ...]}`` — empty
    when step 2 found none — or ``None`` when the sidecar is missing or
    unreadable. ``None`` is UNKNOWN and must never be reported as "none".
    """
    path = Path(processed_dir) / f"{month_str}_processing_metadata.json"
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
        results = meta["site_results"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    issues = []
    for r in results:
        if not isinstance(r, dict) or not r.get("billing_issue"):
            continue
        days = []
        for d in r.get("billing_issue_days") or []:
            try:
                days.append((str(d[0]), float(d[1])))
            except (TypeError, ValueError, IndexError):
                continue
        issues.append({"site": str(r.get("site") or "?"),
                       "llc": str(r.get("llc") or "?"), "days": days})
    return issues


def read_uptime_coverage(processed_dir, month_str: str):
    """The LLCs step 2 measured this month, or ``None`` when the sidecar is
    missing or unreadable. An LLC absent from the set had no uptime check —
    which is not the same as passing it."""
    path = Path(processed_dir) / f"{month_str}_processing_metadata.json"
    try:
        results = json.loads(path.read_text(encoding="utf-8"))["site_results"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {str(r.get("llc")) for r in results if isinstance(r, dict) and r.get("llc")}


def _day_text(days) -> str:
    shown = ", ".join(f"{d} ({p:.0f}%)" for d, p in days[:6])
    more = f" and {len(days) - 6} more" if len(days) > 6 else ""
    return f"{len(days)} day(s): {shown}{more}" if days else "day(s) not listed"


def summary_line(issues) -> str:
    """One console line for step 3's summary."""
    if issues is None:
        return "UNKNOWN (uptime report metadata not found — uptime not checked)"
    if not issues:
        return "✓ none"
    return f"🚨 {len(issues)} site(s) — check PPA billing before sending"


def detail_lines(issues) -> list[str]:
    return [f"{i['site']} [{i['llc']}]: {_day_text(i['days'])}" for i in issues or []]


def subject_tag(issues) -> str:
    """Suffix for the status email subject; empty when there is nothing to say."""
    if issues:
        return f" — CHECK BILLING: {len(issues)} site(s) had a day under 10% uptime"
    if issues is None:
        return " — uptime not checked"
    return ""


def html_section(issues, colours: dict) -> str:
    """Status-email block. Never renders a pass for an unknown."""
    warn = colours.get("warning", "#e36209")
    if issues is None:
        return (f'<h3 style="color:{warn};margin:24px 0 8px;">Uptime Billing Check — '
                'NOT AVAILABLE</h3><p style="color:#586069;font-size:14px;margin:0;">'
                "The uptime report metadata was not found, so days under 10% uptime "
                "were not checked for this run.</p>")
    if not issues:
        return ""
    items = "".join(
        f'<li style="margin:4px 0;"><b>{html.escape(i["site"])}</b> '
        f'({html.escape(i["llc"])}) — {html.escape(_day_text(i["days"]))}</li>'
        for i in issues)
    fail = colours.get("fail", "#cb2431")
    return (f'<h3 style="color:{fail};margin:24px 0 8px;">🚨 Uptime Billing Issues — '
            'Check PPA Billing Before Sending</h3>'
            f'<div style="background:#ffeef0;border-left:4px solid {fail};'
            'padding:12px 16px;border-radius:4px;">'
            '<p style="margin:0 0 8px;font-size:14px;">These sites had at least one day '
            "under 10% uptime. The metered energy for the month may not be what the "
            "PPA should bill; nothing was adjusted automatically.</p>"
            f'<ul style="margin:0;padding-left:20px;font-size:14px;">{items}</ul></div>')
