"""dashboard/state.py — shared dashboard state extracted from dashboard/app.py (A1).

Extracted so ``dashboard/blueprints/*`` import shared state from THIS module
instead of ``dashboard.app`` — app.py at the bottom imports the blueprints,
which previously made ``from dashboard.app import X`` inside a blueprint a
circular import (forcing the ``_run_history``/``request`` alias workarounds).
This module imports nothing from dashboard.*, so both sides can import it
without a cycle. dashboard/app.py re-imports these names, which keeps
``from dashboard.app import X`` working for any external callers.

Run ``python scripts/extract_dashboard_state.py`` (dev-only, not shipped) to
regenerate this file from dashboard/app.py after adding shared state.
"""
from __future__ import annotations

import json
import os
import queue
import re
import structlog
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

from flask import request as flask_request

from core.config_loader import config_path as _config_path, get_config, tenant_project_id
from core.logging_config import configure_logging, strip_ansi
from core.proc import agent_timeout, kill_tree, popen_tree
from core.run_history import RunHistory

configure_logging()
# ── moved from dashboard/app.py (A1): ROOT ──
ROOT = Path(__file__).parent.parent

# ── moved from dashboard/app.py (A1): _VENDOR_MAP_LOCAL ──
_VENDOR_MAP_LOCAL  = ROOT / "config" / "local" / "modules" / "ap-checker" / "vendor-map.json"

# ── moved from dashboard/app.py (A1): _VENDOR_MAP_LEGACY ──
_VENDOR_MAP_LEGACY = ROOT / "modules" / "ap-checker" / "vendor-map.json"

# ── moved from dashboard/app.py (A1): VENDOR_MAP_PATH ──
VENDOR_MAP_PATH = _VENDOR_MAP_LEGACY if (
    _VENDOR_MAP_LEGACY.exists() and not _VENDOR_MAP_LOCAL.exists()
) else _VENDOR_MAP_LOCAL

# ── moved from dashboard/app.py (A1): request ──
request = flask_request

# ── moved from dashboard/app.py (A1): logger ──
logger = structlog.get_logger(__name__)

# ── moved from dashboard/app.py (A1): _parse_dt ──
def _parse_dt(dt_str):
    """Strip tzinfo from DB ISO strings so arithmetic with datetime.now() is safe."""
    if not dt_str:
        return None
    dt = datetime.fromisoformat(str(dt_str))
    return dt.replace(tzinfo=None) if dt.tzinfo else dt

# ── moved from dashboard/app.py (A1): _IAP_JWT_AUDIENCE ──
_IAP_JWT_AUDIENCE = os.environ.get("IAP_JWT_AUDIENCE", "").strip()

# ── moved from dashboard/app.py (A1): _IAP_CERTS_URL ──
_IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"

# ── moved from dashboard/app.py (A1): _UNSET ──
_UNSET = object()

# ── moved from dashboard/app.py (A1): _verified_iap_email ──
def _verified_iap_email():
    """Return the email from a *cryptographically verified* IAP assertion, else None.

    ``X-Goog-Authenticated-User-Email`` is an ordinary request header — trusting
    it directly means anyone who can reach the backend can impersonate any user.
    GCP IAP also sends ``X-Goog-IAP-JWT-Assertion``, a Google-signed JWT; this
    verifies its signature and expiry against Google's public keys and returns
    the authoritative ``email`` claim. Set ``IAP_JWT_AUDIENCE`` to the backend
    service audience to additionally pin ``aud`` (strongest check); unset, the
    signature + expiry are still enforced. Result is cached per request.
    """
    from flask import g
    cached = getattr(g, "_iap_verified_email", _UNSET)
    if cached is not _UNSET:
        return cached
    email = None
    assertion = flask_request.headers.get("X-Goog-IAP-JWT-Assertion")
    if assertion:
        try:
            from google.oauth2 import id_token
            from google.auth.transport import requests as google_requests
            claims = id_token.verify_token(
                assertion,
                google_requests.Request(),
                audience=_IAP_JWT_AUDIENCE or None,
                certs_url=_IAP_CERTS_URL,
            )
            email = (claims.get("email") or "").strip().lower() or None
        except Exception as e:
            logger.warning("IAP JWT assertion verification failed: %s", e)
            email = None
    g._iap_verified_email = email
    return email

# ── moved from dashboard/app.py (A1): CONFIG_PATH ──
CONFIG_PATH = _config_path("office-config.json")

with open(CONFIG_PATH) as f:
    CONFIG = json.load(f)

# ── moved from dashboard/app.py (A1): _LLM_CFG_PATH ──
_LLM_CFG_PATH = _config_path("llm.json")

with open(_LLM_CFG_PATH) as _f:
    _LLM_CFG = json.load(_f)

# ── moved from dashboard/app.py (A1): SPLASH_DURATION_MS ──
SPLASH_DURATION_MS = int(_LLM_CFG.get("splash_duration_ms", 20000))

# ── moved from dashboard/app.py (A1): history ──
history = RunHistory()

# ── moved from dashboard/app.py (A1): VERSION ──
VERSION = "1.0.0"

# ── moved from dashboard/app.py (A1): DASHBOARD_START ──
DASHBOARD_START = datetime.now()

# ── moved from dashboard/app.py (A1): SERVICE_STARTS_PATH ──
SERVICE_STARTS_PATH = ROOT / "db" / "service_starts.json"

# ── Cloud Run job names ──────────────────────────────────────────────────────
# DERIVED from infra/gcp/gcp_joblist.py — the same module the Pulumi program
# uses to CREATE these jobs — so the dashboard cannot drift from what is
# deployed. It previously kept a hand-maintained dict of 10 names against 27
# runnable keys. Consequences, all found 2026-08-16 by the autonomous
# production loop and invisible until someone clicked Launch:
#   * 13 agents with deployed, scheduled jobs (market_feed, storage_monitor,
#     dscr_monitor, …) 500'd on every manual launch — `_CLOUD_RUN_JOB_NAMES[key]`
#     raised KeyError, which surfaced as "Cloud Run trigger failed: 'market_feed'".
#   * `warehouse` pointed at "sipp-warehouse"; the deployed job is
#     "sipp-warehouse-rebuild", so its trigger 404'd.
# Their SCHEDULED runs were fine throughout — Cloud Scheduler triggers the job
# directly and never passes through here — which is why nothing noticed.
#
# Script jobs are not agents and their names are not derivable from an agent
# key, so they stay explicit; the values are asserted against SCRIPT_JOBS by
# tests/unit/test_dashboard_cloud_run_job_names.py.
_SCRIPT_JOB_NAMES = {
    "warehouse": "sipp-warehouse-rebuild",
    "rag_index": "sipp-rag-index",
}


def cloud_run_job_name(agent_key: str) -> str:
    """Cloud Run job name for a launchable key.

    Raises LookupError naming the reason when the key has no job, rather than
    letting a bare KeyError become an opaque 500.
    """
    if agent_key in _SCRIPT_JOB_NAMES:
        return _SCRIPT_JOB_NAMES[agent_key]

    # core.gcp_jobs, NOT infra/gcp/gcp_joblist: .dockerignore excludes infra/
    # from every image, so an infra import here worked on the host (where the
    # unit tests run) and answered `No module named 'gcp_joblist'` on every
    # production GUI launch — found 2026-08-17 by the autonomous loop's first
    # Loop-2 click. The deploy-time joblist imports the same rule from core,
    # so the two readers still cannot drift.
    from core.gcp_jobs import gcp_job_name

    agents = (get_config("office-config") or {}).get("agents", {}) or {}
    agent = agents.get(agent_key)
    if agent is None:
        raise LookupError(
            f"no Cloud Run job for {agent_key!r}: it is not an agent in "
            f"office-config.json and not a known script job"
        )
    if agent.get("cloud_run") is not True:
        raise LookupError(
            f"no Cloud Run job for {agent_key!r}: it is marked cloud_run=false "
            f"(a Local Service needing an interactive desktop), so it runs "
            f"locally and cannot be triggered in the cloud"
        )
    return gcp_job_name(agent_key)

# ── moved from dashboard/app.py (A1): _JOB_MODULE_OVERRIDES ──
# DERIVED from core.gcp_jobs.SHARED_JOB — every agent that rides another
# agent's job must tell that job which module to run. The hand-written copy
# listed om_weekly and om_threads only, so a dashboard launch of om_case_agent
# would have started sipp-om-manager WITHOUT an override and run the full O&M
# pipeline (vendor dispatch included) instead of the case agent.
from core.gcp_jobs import SHARED_JOB as _SHARED_JOB  # noqa: E402

_JOB_MODULE_OVERRIDES = {rider: rider for rider in _SHARED_JOB}

# ── moved from dashboard/app.py (A1): AGENT_RUN_CONFIGS ──
# Default portfolio config id for this deployment, derived from tenant identity
# (config/tenant.json → tenant_id). Never hardcode "port_1" in source.
_DEFAULT_PORTFOLIO = f"port_{get_config('tenant').get('tenant_id', '')}"
AGENT_RUN_CONFIGS = {
    "ar_checker": {"script": "modules/ar-checker/scripts/run-ar-check.py", "flags": [
        {"name": "months",   "type": "int",  "default": "",    "label": "Months back",   "help": "How many complete months to scan (blank = 3; ignored when Year is set)"},
        {"name": "dry_run",  "type": "bool", "default": False, "label": "Dry run",       "help": "Preview only — no DB writes"},
        {"name": "draft",    "type": "bool", "default": False, "label": "Save as draft", "help": "Save email as Gmail draft"},
        {"name": "no_email", "type": "bool", "default": False, "label": "Skip email",    "help": "Do not send or draft any email"},
        {"name": "rescan",   "type": "bool", "default": False, "label": "Re-scan PDFs",  "help": "Force re-parse of all PPA PDFs"},
        {"name": "rematch",  "type": "bool", "default": False, "label": "Re-match",      "help": "Redo all AR matching"},
        {"name": "llc", "type": "str", "default": "", "label": "LLC filter", "help": "Process specific LLC only"},
        {"name": "year", "type": "str", "default": "", "label": "Year", "help": "YYYY (blank = current)"},
        {"name": "bank_only", "type": "bool", "default": False, "label": "Bank only", "help": "Fetch bank deposits only"},
        {"name": "ppa_only", "type": "bool", "default": False, "label": "PPA only", "help": "Fetch PPA invoices only"},
        {"name": "qbo_only", "type": "bool", "default": False, "label": "QBO only", "help": "Fetch QBO data only"},
        {"name": "match_only", "type": "bool", "default": False, "label": "Match only", "help": "Run matching step only"},
        {"name": "report_only", "type": "bool", "default": False, "label": "Report only", "help": "Generate report only"},
        {"name": "list_accounts", "type": "bool", "default": False, "label": "List accounts", "help": "Print QBO accounts and exit"},
        {"name": "output", "type": "str", "default": "", "label": "Output path", "help": "Save report to path"},
        {"name": "use_pdf_bank", "type": "bool", "default": False, "label": "Use PDF bank", "help": "Parse bank deposits from PDF statements"}
    ]},
    "ap_checker": {"script": "modules/ap-checker/scripts/run-ap-checker.py", "flags": [
        {"name": "dry_run",      "type": "bool", "default": False, "label": "Dry run",      "help": "Preview only"},
        {"name": "retry_errors", "type": "bool", "default": False, "label": "Retry errors", "help": "Re-attempt error-state invoices"},
        {"name": "no_summary",   "type": "bool", "default": False, "label": "Skip summary", "help": "Skip daily summary email"},
        {"name": "fetch_only", "type": "bool", "default": False, "label": "Fetch only", "help": "Run Step 1 (Gmail fetch) only"},
        {"name": "parse_only", "type": "bool", "default": False, "label": "Parse only", "help": "Run Step 2 (parse) only"},
        {"name": "closeout_only", "type": "bool", "default": False, "label": "Closeout only", "help": "Run Step 4 (file to Drive) only"},
        {"name": "queue_only", "type": "bool", "default": False, "label": "Queue only", "help": "Process queue-approval items only"},
        {"name": "reparse_invoice", "type": "int", "default": "", "label": "Re-parse invoice ID", "help": "Re-parse the invoice with this database id"},
        {"name": "retry_missing_files", "type": "bool", "default": False, "label": "Retry missing", "help": "Re-fetch missing PDF files from Gmail"},
        {"name": "config", "type": "str", "default": "", "label": "Config path", "help": "Path to custom AP config JSON"},
        {"name": "open", "type": "bool", "default": False, "label": "Open invoices", "help": "Process open-status invoices"},
        {"name": "list_vendors", "type": "bool", "default": False, "label": "List vendors", "help": "Print vendor list and exit"},
        {"name": "status", "type": "bool", "default": False, "label": "Status only", "help": "Print status summary and exit"}
    ]},
    "ppa_invoicing": {"script": "modules/ppa-invoicing/scripts/run-pipeline.py", "flags": [
        {"name": "month",        "type": "str",  "default": "",    "label": "Month (YYYY-MM)",  "help": "Blank = previous month"},
        {"name": "dry_run",      "type": "bool", "default": False, "label": "Dry run",          "help": "Preview only — no emails, no DB writes"},
        {"name": "no_email",     "type": "bool", "default": False, "label": "Skip email",       "help": "Skip status report email"},
        {"name": "skip_archive", "type": "bool", "default": False, "label": "Skip archive",     "help": "Skip Step 4 archive to storage"},
    ]},
    "om_manager": {"script": "modules/om-manager/scripts/run-om-manager.py", "flags": [
        {"name": "dry_run", "type": "bool",     "default": False, "label": "Dry run", "help": "No Gmail or DB writes"},
        {"name": "step",    "type": "dropdown", "default": "",    "label": "Step",    "help": "Run one step only",
         "options": [{"value": "", "label": "All steps"}, {"value": "1", "label": "1 — Parse AlsoEnergy"},
                     {"value": "6", "label": "6 — Vendor reports"},
                     {"value": "7", "label": "7 — Vendor correspondence"},
                     {"value": "2", "label": "2 — Triage"},  {"value": "3", "label": "3 — Dispatch"}]},
        {"name": "no_email", "type": "bool", "default": False, "label": "Skip email", "help": "Do not send or draft any email"}
    ]},
    "om_weekly": {"script": "modules/om-manager/scripts/run-weekly-report.py", "flags": [
        {"name": "dry_run",           "type": "bool", "default": False, "label": "Dry run",          "help": "Excel only, no email"},
        {"name": "send",              "type": "bool", "default": False, "label": "Send immediately",  "help": "Force-send email"},
        {"name": "skip_qbo",          "type": "bool", "default": False, "label": "Skip QBO",          "help": "Use cached DB data"},
        {"name": "skip_invoice_scan", "type": "bool", "default": False, "label": "Skip invoice scan", "help": "Skip Google Drive \\ PDF scan"},
        {"name": "no_email", "type": "bool", "default": False, "label": "Skip email", "help": "Excel only, no email"},
        {"name": "output", "type": "str", "default": "", "label": "Output path", "help": "Save to custom path"}
    ]},
    "entity_calendar": {"script": "modules/entity-calendar/scripts/scrape-incorp.py", "flags": [
        {"name": "dry_run",  "type": "bool", "default": False, "label": "Dry run",   "help": "No DB writes, no emails"},
        {"name": "no_email", "type": "bool", "default": False, "label": "Skip email", "help": "Write to DB but skip email draft"},
        {"name": "debug", "type": "bool", "default": False, "label": "Debug", "help": "Verbose debug output"}
    ]},
    "infra_check": {"script": "modules/infra-check/scripts/run-infra-check.py", "flags": [
        {"name": "json", "type": "bool", "default": False, "label": "JSON output", "help": "Output results as JSON"}
    ]},
    "warehouse": {"script": "scripts/run_warehouse.py", "flags": []},
    "lender_packager": {"script": "modules/lender-packager/scripts/run_lender_packager.py", "flags": [
        {"name": "scope",     "type": "dropdown", "default": "portfolio", "label": "Scope", "help": "Report scope",
         "options": [{"value": "portfolio", "label": "Portfolio"}, {"value": "spv", "label": "SPV (per-LLC)"}]},
        {"name": "portfolio", "type": "str",  "default": _DEFAULT_PORTFOLIO, "label": "Portfolio", "help": "Portfolio config id (blank = all)"},
        {"name": "period",    "type": "str",  "default": "",         "label": "Period",    "help": "YYYY-MM or YYYY-Qn (blank = current month)"},
        {"name": "dry_run",   "type": "bool", "default": False,      "label": "Dry run",   "help": "Collect + report counts only"},
    ]},
    "rag_index": {"script": "scripts/rag_index.py", "flags": [
        {"name": "incremental", "type": "bool", "default": True,
         "label": "Incremental", "help": "Only index rows from last 24h"},
        {"name": "full", "type": "bool", "default": False,
         "label": "Full rebuild", "help": "Re-index all rows"},
    ]},
    "om_threads": {"script": "modules/om-manager/scripts/4-monitor-threads.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
        {"name": "incident", "type": "str", "default": "", "label": "Incident ID", "help": "Process specific incident ID"},
        {"name": "no_email", "type": "bool", "default": False, "label": "Skip email", "help": "Do not send email"}
    ]},
    # Local Service — drives a HEADED Chromium so a human can complete bank MFA.
    # Both help strings used to be wrong: --dry-run still opens the browser (it
    # skips only the file writes, see download-statements.py), and --no-email is
    # accepted but ignored — the summary email is always sent.
    # The date range and bank picker lived on the :5051 mini-dashboard, which
    # the 2026-07-25 migration deleted without carrying them here — so the
    # modal could only run "previous month, all banks". run-monthly.py takes
    # MM-YYYY (parse_month_range), hence the mmyyyy type, not month (YYYY-MM).
    "bank_downloader": {"script": "modules/bank-downloader/scripts/run-monthly.py", "flags": [
        {"name": "start_date", "type": "mmyyyy", "default": "", "label": "Start month (MM-YYYY)", "help": "First statement month (blank = previous month)"},
        {"name": "end_date",   "type": "mmyyyy", "default": "", "label": "End month (MM-YYYY)",   "help": "Last statement month (blank = same as start)"},
        {"name": "bank",       "type": "dropdown", "default": "", "label": "Bank", "help": "Limit to one bank",
         "options": [{"value": "", "label": "All banks"}, {"value": "bank_1", "label": "bank_1 — SunWest"},
                     {"value": "bank_2", "label": "bank_2 — F&M"}, {"value": "bank_3", "label": "bank_3 — Bluevine"},
                     {"value": "bank_4", "label": "bank_4 — NBKC"}]},
        {"name": "dry_run",  "type": "bool", "default": False, "label": "Dry run",  "help": "Opens the browser as usual; skips saving statements"},
        {"name": "no_email", "type": "bool", "default": False, "label": "Skip email","help": "Accepted but ignored — the summary email is always sent"},
    ]},
    "cash_management": {"script": "modules/cash-management/scripts/run-cash-management.py", "flags": [
        {"name": "month",         "type": "str",  "default": "",    "label": "Month",         "help": "YYYY-MM (blank = next calendar month)"},
        {"name": "send",          "type": "bool", "default": False, "label": "Send email",    "help": "Send immediately (not draft)"},
        {"name": "skip_balances", "type": "bool", "default": False, "label": "Skip balances", "help": "Reuse existing balance JSON from today"},
    ]},
    "file_renamer": {"script": "modules/file-renamer/rename-workflow.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "Preview renames, no writes"},
    ]},
    "meter_trueup": {"script": "modules/meter-trueup/scripts/fetch_meter_readings.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "Compute but skip DB write"},
        {"name": "year",    "type": "str",  "default": "",    "label": "Year",    "help": "Period year (blank = last month)"},
        {"name": "month",   "type": "str",  "default": "",    "label": "Month",   "help": "Period month (blank = last month)"},
    ]},
    "dscr_monitor": {"script": "modules/dscr-monitor/scripts/run_dscr_monitor.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
        {"name": "year",    "type": "str",  "default": "",    "label": "Year",    "help": "YYYY (blank = current)"},
        {"name": "month",   "type": "str",  "default": "",    "label": "Month",   "help": "MM (blank = current)"},
    ]},
    "rec_tracker": {"script": "modules/rec-tracker/scripts/run_rec_tracker.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
        {"name": "year",    "type": "str",  "default": "",    "label": "Year",    "help": "YYYY (blank = current year)"},
    ]},
    "tax_equity": {"script": "modules/tax-equity/scripts/run_tax_equity.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
        {"name": "year",    "type": "str",  "default": "",    "label": "Year",    "help": "YYYY (blank = current year)"},
    ]},
    "reserve_manager":  {"script": "modules/reserve-manager/scripts/run_reserve_manager.py",  "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
    ]},
    "debt_register":    {"script": "modules/debt-register/scripts/run_debt_register.py",      "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
    ]},
    "sale_leaseback":   {"script": "modules/sale-leaseback/scripts/run_sale_leaseback.py",    "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "No DB writes"},
    ]},
    "pm_scheduler":     {"script": "modules/pm-scheduler/scripts/run_pm_scheduler.py",        "flags": [
        {"name": "dry_run",    "type": "bool", "default": False, "label": "Dry run",    "help": "No DB writes"},
        {"name": "check_only", "type": "bool", "default": False, "label": "Check only", "help": "Report due items, no work orders created"},
    ]},
    "contract_ledger":  {"script": "modules/contract-ledger/scripts/run_contract_ledger.py",  "flags": []},
    "market_feed":      {"script": "modules/market-feed/scripts/run_market_feed.py",          "flags": []},
    "bess_sizing":      {"script": "modules/bess-sizing/scripts/run_bess_sizing.py",          "flags": [
        {"name": "llc", "type": "dropdown", "default": "", "label": "LLC",
         "help": "Project Co to size for (required)",
         "options_source": "spv_sizing_defaults"},
        {"name": "peak_kw",     "type": "str",   "default": "100", "label": "Peak kW",      "help": "Peak load kW"},
        {"name": "annual_kwh",  "type": "str",   "default": "",    "label": "Annual kWh",   "help": "Annual consumption kWh"},
        {"name": "dry_run",     "type": "bool",  "default": False, "label": "Dry run",      "help": "No DB writes"},
        {"name": "cost_per_kw", "type": "str", "default": "", "label": "Cost $/kW", "help": "BESS cost per kW"},
        {"name": "cost_per_kwh", "type": "str", "default": "", "label": "Cost $/kWh", "help": "BESS cost per kWh"},
        {"name": "cycle_life", "type": "str", "default": "", "label": "Cycle life", "help": "Battery cycle life rating"},
        {"name": "degradation_pct", "type": "str", "default": "", "label": "Degradation %", "help": "Annual degradation percentage"},
        {"name": "avg_spread", "type": "str", "default": "", "label": "Avg spread", "help": "Average energy price spread ($/kWh)"}
    ]},
    "curtailment_tracker": {"script": "modules/curtailment-tracker/scripts/run_curtailment_tracker.py", "flags": [
        {"name": "dry_run",      "type": "bool",  "default": False, "label": "Dry run",      "help": "No DB writes"},
        {"name": "month",        "type": "month", "default": "",    "label": "Month",        "help": "YYYY-MM (overrides lookback; blank = use lookback days)"},
        {"name": "lookback_days","type": "str",   "default": "7",   "label": "Lookback days","help": "Days to look back (default 7)"},
        {"name": "site_id",      "type": "str",   "default": "",    "label": "Site ID",       "help": "Specific site_id to check (blank = all)"},
    ]},
    "storage_monitor": {"script": "modules/storage-monitor/scripts/run_storage_monitor.py", "flags": [
        {"name": "dry_run", "type": "bool", "default": False, "label": "Dry run", "help": "Preview without writing"},
        {"name": "date",    "type": "str",  "default": "",    "label": "Date",    "help": "Target date YYYY-MM-DD (blank = yesterday)"},
    ]},
}

# ── moved from dashboard/app.py (A1): _RUNNABLE_AGENTS ──
_RUNNABLE_AGENTS = set(AGENT_RUN_CONFIGS.keys())

# ── moved from dashboard/app.py (A1): _PF_ROLE_NAMES ──
_PF_ROLE_NAMES = ("finance", "field_ops", "analyst", "admin")

# ── moved from dashboard/app.py (A1): _flags_to_cli_args ──
def _spv_sizing_options() -> list:
    """Project-company options for the BESS sizing dropdown, with prefills.

    Each option carries the values the calculator should fill in when it is
    picked, so the Run modal reproduces the Sizing Calculator page's
    behaviour from the SAME query rather than a second implementation.
    Imported lazily: dashboard.blueprints.om imports THIS module, so a
    module-level import here would be circular.
    """
    from dashboard.blueprints.om import storage_sizing_defaults

    options = []
    for site in storage_sizing_defaults():
        project_co = site.get("project_co")
        if not project_co:
            continue
        prefill = {}
        if site.get("system_kw_dc"):
            prefill["peak_kw"] = site["system_kw_dc"]
        if site.get("annual_kwh"):
            prefill["annual_kwh"] = site["annual_kwh"]
        options.append({"value": project_co, "label": project_co, "prefill": prefill})
    return options


# name -> callable returning [{"value", "label", "prefill"?}]. A flag whose
# options cannot be known until request time (they depend on the database and
# on the caller's entitled portfolios) names a source here instead of carrying
# a static "options" list.
OPTION_SOURCES = {
    "spv_sizing_defaults": _spv_sizing_options,
}


def resolve_flag_options(flag_def: dict) -> list:
    """The concrete options for a flag — static list or resolved source."""
    source = flag_def.get("options_source")
    if source:
        resolver = OPTION_SOURCES.get(source)
        if resolver is None:
            raise ValueError(f"Unknown options_source: {source!r}")
        return resolver()
    return list(flag_def.get("options", []))


def resolved_run_configs() -> dict:
    """AGENT_RUN_CONFIGS for the BROWSER: flags only, options resolved.

    The template used to carry a hand-maintained JS copy of this structure
    (AGENT_RUN_CONFIGS_JS). The two drifted — bess_sizing's `llc` help text
    differed between them, and a dropdown fix landed on one surface only —
    so the browser now renders from THIS definition. Script paths are
    deliberately not included: the client never needs them.
    """
    out = {}
    for key, cfg in AGENT_RUN_CONFIGS.items():
        flags = []
        for flag_def in cfg.get("flags", []):
            flag = {k: v for k, v in flag_def.items() if k != "options_source"}
            if flag_def.get("options_source"):
                try:
                    flag["options"] = resolve_flag_options(flag_def)
                except Exception:
                    # An unreachable database must not blank the whole modal:
                    # render the field with no options rather than 500 the
                    # page. The empty list is visible; a missing field is not.
                    logger.exception("Could not resolve options for %s.%s",
                                     key, flag_def.get("name"))
                    flag["options"] = []
            flags.append(flag)
        out[key] = {"flags": flags}
    return out


def _flags_to_cli_args(agent_key: str, flags_input: dict) -> list:
    cli_args = []
    for flag_def in AGENT_RUN_CONFIGS[agent_key]["flags"]:
        name = flag_def["name"]
        flag_type = flag_def["type"]
        value = flags_input.get(name)
        cli_flag = "--" + name.replace("_", "-")
        if flag_type == "bool":
            if value in (True, "true", "1", 1):
                cli_args.append(cli_flag)
        elif flag_type == "int":
            if value is not None and str(value) != "":
                if not re.match(r"^\d{1,6}$", str(value)):
                    raise ValueError(f"Invalid int for {name}: {value!r}")
                cli_args.extend([cli_flag, str(value)])
        elif flag_type == "str":
            if value and str(value).strip():
                safe = str(value).strip()
                if not re.match(r"^[\w./ -]{1,80}$", safe):
                    raise ValueError(f"Invalid value for {name}: {value!r}")
                # `.` and `/` are permitted for genuine path flags (output,
                # config, path), so reject traversal and absolute paths here —
                # these values become argv elements to a local process.
                if ".." in safe or safe.startswith("/"):
                    raise ValueError(f"Path traversal/absolute path not allowed for {name}: {value!r}")
                cli_args.extend([cli_flag, safe])
        elif flag_type == "month":
            if value and str(value).strip():
                if not re.match(r"^\d{4}-\d{2}$", str(value).strip()):
                    raise ValueError(f"Invalid month for {name}: {value!r} (expected YYYY-MM)")
                cli_args.extend([cli_flag, str(value).strip()])
        elif flag_type == "mmyyyy":
            # run-monthly.py's parse_month_range splits MM-YYYY with no range
            # check ("2026-09" silently parses as month 2026), so validate here.
            if value and str(value).strip():
                if not re.match(r"^(0[1-9]|1[0-2])-\d{4}$", str(value).strip()):
                    raise ValueError(f"Invalid month for {name}: {value!r} (expected MM-YYYY)")
                cli_args.extend([cli_flag, str(value).strip()])
        elif flag_type == "dropdown":
            # Resolve the source for a dynamic dropdown rather than reading a
            # static list that is not there: this value becomes argv, so it is
            # validated against what the CALLER is actually allowed to pick
            # (the resolver is RBAC-scoped), never trusted from the client.
            allowed = [opt["value"] for opt in resolve_flag_options(flag_def)]
            if value is not None and str(value) != "":
                if str(value) not in allowed:
                    raise ValueError(f"Invalid option for {name}: {value!r}")
                cli_args.extend([cli_flag, str(value)])
    return cli_args

# ── moved from dashboard/app.py (A1): _stream_local ──
def agent_dispatch_mode() -> str:
    """Where an on-demand agent run executes: "cloud", "local", or the name of a
    platform that has no wiring yet ("azure" / "aws").

    ONE definition, because /api/execute and /api/ap/fetch-mail must agree — two
    copies of this predicate would let the same host answer differently
    depending on which button was pressed. Same rule as CRITICAL_CHECKS and
    core/gcp_jobs.py.

    Note CLOUD_RUN=1 is exported by cloud-entrypoint.sh for LOCAL DOCKER as well
    as Cloud Run, so a compose dashboard dispatches Cloud Run jobs. That is
    existing behaviour (the local stack points at Cloud SQL under
    DEPLOY_PROFILE=cloud), preserved deliberately rather than special-cased.
    """
    platform = os.environ.get("CLOUD_PLATFORM")
    if platform in ("azure", "aws"):
        return platform
    if platform == "gcp" or os.environ.get("CLOUD_RUN") or os.environ.get("K_SERVICE"):
        return "cloud"
    return "local"

def _start_local_agent(agent_key: str, script_path: Path, cli_args: list):
    """Start a local agent in a background thread. Returns (run_id, lines, DONE).

    The agent is owned by that thread, not by whoever called this — so a caller
    that never reads `lines` (the AP fetch button, which polls run history
    instead of streaming) gets exactly the same recorded run as the SSE viewer.
    Draining `lines` is optional; the worker never blocks on it.

    `_stream_local` is the SSE view over this. Keep the two separate: the whole
    point of the split is that starting the work does not require a reader.

    This used to run the subprocess inline and kill it on GeneratorExit — which
    Flask raises as soon as the HTTP stream is cancelled. Cancelling is easy and
    accidental: the ✕ button, a stray click on the modal backdrop, a page
    reload. So a click outside the dialog SIGKILLed the agent partway through,
    and the run was recorded rc=-1 "client disconnected" and reviewed as a
    HIGH-risk failure. Run #943 died that way 95s into an AR reconciliation,
    after it had already scanned five invoices — the worst moment to stop, since
    an agent halfway through its writes leaves partial state behind.

    The worker always drains stdout and always calls finish_run + the supervisor
    review, so a disconnected run still lands in history with its real result.
    """
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, str(script_path)] + cli_args
    cwd = str(script_path.parent.parent)

    agent_cfg  = CONFIG.get("agents", {}).get(agent_key, {})
    agent_name = agent_cfg.get("name", agent_key.replace("_", " ").title())
    run_id = history.start_run(agent_key=agent_key, agent_name=agent_name,
                               args=[str(a) for a in cli_args],
                               triggered_by="dashboard")
    t0 = datetime.now()

    # Unbounded on purpose: the worker must never block on a viewer that stopped
    # reading. It holds the same output stdout_buf already accumulates.
    lines: queue.Queue = queue.Queue()
    _DONE = object()

    def _finish(rc, stdout, stderr=""):
        duration = (datetime.now() - t0).total_seconds()
        try:
            history.finish_run(run_id=run_id, returncode=rc,
                               stdout=stdout, stderr=stderr,
                               duration_secs=duration)
        except Exception:
            logger.exception("Could not record run %s for %s", run_id, agent_key)
        try:
            from core.llm_client import LLMClient
            from core.supervisor import Supervisor
            sup = Supervisor(LLMClient(), history)
            sup.review(run_id=run_id, agent_key=agent_key, agent_name=agent_name,
                       stdout=stdout, stderr=stderr, returncode=rc,
                       duration_seconds=duration)
        except Exception as _exc:
            logger.warning("Supervisor review failed for %s: %s", agent_key, _exc)

    def _worker():
        """Own the subprocess start-to-finish, whoever is (or isn't) watching."""
        stdout_buf: list[str] = []
        proc = None
        rc, err = 1, ""
        timed_out = threading.Event()
        try:
            # New session + a timer: before this the dashboard path had NO
            # timeout at all, and a kill reached only the direct child.
            proc = popen_tree(
                cmd, cwd=cwd, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=1, universal_newlines=True, encoding="utf-8", errors="replace",
            )
            limit = agent_timeout()

            def _expire():
                timed_out.set()
                kill_tree(proc)

            timer = threading.Timer(limit, _expire)
            timer.daemon = True
            timer.start()
            for line in proc.stdout:
                # Strip colour here rather than at each consumer: this one call
                # cleans the run popup, the stdout stored on the run record, and
                # the text handed to the supervisor LLM.
                text = strip_ansi(line).rstrip()
                stdout_buf.append(text)
                lines.put(text)
            proc.wait()
            timer.cancel()
            rc = proc.returncode
            if timed_out.is_set():
                rc = -1
                err = f"TIMEOUT after {limit}s"
                stdout_buf.append(f"[TIMEOUT] killed after {limit}s")
                lines.put(f"[TIMEOUT] killed after {limit}s")
        except Exception as exc:
            logger.exception("Agent %s (run %s) failed to execute", agent_key, run_id)
            rc, err = 1, str(exc)
            stdout_buf.append(f"[ERROR] {exc}")
            lines.put(f"[ERROR] {exc}")
        finally:
            if proc and proc.poll() is None:   # only on an exception path
                kill_tree(proc)
            _finish(rc, "\n".join(stdout_buf), err)
            lines.put(_DONE)

    # daemon: an interpreter shutdown kills the agent either way, and a
    # non-daemon thread would just stall the shutdown for the run's duration.
    threading.Thread(target=_worker, name=f"agent-{agent_key}-{run_id}",
                     daemon=True).start()

    return run_id, lines, _DONE

def _stream_local(agent_key: str, script_path: Path, cli_args: list):
    """Stream a locally-executed agent's output as SSE.

    A viewer over `_start_local_agent`, nothing more. The run popup is a viewer;
    closing it stops the viewing, not the work — pinned by
    tests/unit/test_run_streaming.py.
    """
    run_id, lines, _DONE = _start_local_agent(agent_key, script_path, cli_args)

    try:
        while True:
            item = lines.get()
            if item is _DONE:
                break
            yield f"data: {item}\n\n"
        yield "data: [DONE]\n\n"
    except GeneratorExit:
        logger.info("Run %s (%s): viewer disconnected — the agent keeps running",
                    run_id, agent_key)
        raise

# ── moved from dashboard/app.py (A1): _trigger_cloud_run_job ──
def _trigger_cloud_run_job(agent_key: str, cli_args: list) -> dict:
    import google.auth
    import google.auth.transport.requests
    import requests as _requests

    job_name = cloud_run_job_name(agent_key)
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or tenant_project_id()
    region = os.environ.get("CLOUD_RUN_REGION", "us-central1")

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    auth_req = google.auth.transport.requests.Request()
    creds.refresh(auth_req)

    url = (
        f"https://{region}-run.googleapis.com/apis/run.googleapis.com/v1/"
        f"namespaces/{project}/jobs/{job_name}:run"
    )

    overrides: dict = {}
    if cli_args:
        overrides["containerOverrides"] = [{"args": cli_args}]
    # Who pressed the button: the job's baked-in SIPP_TRIGGER says
    # cloud_scheduler, so a dashboard launch overrides it for this execution.
    co = overrides.setdefault("containerOverrides", [{}])[0]
    co.setdefault("env", []).append({"name": "SIPP_TRIGGER", "value": "dashboard"})
    if agent_key in _JOB_MODULE_OVERRIDES:
        co.setdefault("env", []).append(
            {"name": "AGENT_MODULE", "value": _JOB_MODULE_OVERRIDES[agent_key]})

    body = {"overrides": overrides} if overrides else {}
    resp = _requests.post(
        url,
        headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
        json=body,
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    execution_name = data.get("metadata", {}).get("name", "")
    return {"status": "queued", "job_name": job_name, "execution_name": execution_name}

# ── moved from dashboard/app.py (A1): _derive_vendor_from_sender ──
def _derive_vendor_from_sender(sender: str) -> str:
    """Derive a vendor folder name from an email sender string."""
    import re as _re
    m = _re.search(r"@([^>]+)", sender)
    if m:
        domain_part = m.group(1).split(".")[0]
        name = _re.sub(r"[^A-Za-z0-9 \-]", "", domain_part).strip()
        if len(name) > 3:
            return name.title()
    return f"Unknown_{datetime.now().strftime('%Y-%m-%d')}"

# ── moved from dashboard/app.py (A1): _iap_actor ──
def _iap_actor() -> str:
    """Return the VERIFIED IAP-authenticated user email for audit attribution,
    or 'user:dashboard' when not behind IAP / the assertion is unverifiable."""
    return _verified_iap_email() or "user:dashboard"

# ── moved from dashboard/app.py (A1): _get_ap_inbox_root ──
def _get_ap_inbox_root():
    """Load the inbox root path from AP config, via the config resolver.

    This used to open `modules/ap-checker/ap-config.json` directly — a path that
    does not exist in the repo (the real file lives in
    `config/local/modules/ap-checker/`), so it silently returned the default.
    CLAUDE.md (*Never open a config path directly*): resolve through
    `module_config_path`, which checks `config/local/modules/...` first.
    """
    from core.config_loader import module_config_path
    try:
        path = module_config_path("ap-checker", "ap-config.json")
        if path.exists():
            with open(path) as f:
                return json.load(f).get("paths", {}).get("inbox_folder", "Invoices/Inbox")
        logger.warning("AP inbox root: no ap-config.json at %s — using default", path)
    except Exception:
        logger.exception("AP inbox root: config resolution failed")
    return "Invoices/Inbox"

# ── moved from dashboard/app.py (A1): _triage_cache_lock ──
_triage_cache_lock = __import__("threading").Lock()

# ── moved from dashboard/app.py (A1): _triage_cache ──
_triage_cache: dict = {}

# ── moved from dashboard/app.py (A1): _TRIAGE_CACHE_TTL ──
_TRIAGE_CACHE_TTL = 300

# ── moved from dashboard/app.py (A1): _invalidate_triage_cache ──
def _invalidate_triage_cache():
    """Clear the triage cache so next request fetches fresh data.

    Keyed by `since_days`, and every key is cleared: a route that moves a Drive
    file or writes an invoice row cannot know which windows it affected. A
    single unkeyed entry is what let Full History (?since_days=0) be answered
    from the 30-day list within the TTL.
    """
    with _triage_cache_lock:
        _triage_cache.clear()

# ── moved from dashboard/app.py (A1): _SEED_PROMPTS ──
_SEED_PROMPTS = [
    {"label": "PPA rev Jan",    "prompt": "what was PPA revenue in January 2026?"},
    {"label": "P&L by LLC",    "prompt": "show me P&L by LLC for 2026"},
    {"label": "Open AR",       "prompt": "which AR invoices are unmatched this month?"},
    {"label": "Equip incidents", "prompt": "open equipment incidents with revenue at risk"},
    {"label": "Run AR check",  "prompt": "run the AR check for the last 3 months"},
]
