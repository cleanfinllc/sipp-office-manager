# AGENTS.md — Agentic Services Catalog & Run Lifecycle

> **Audience:** AI coding agents working on this repo.
> **Sanitization:** all identity values (company names, emails, entity/LLC names,
> project ids) live in `config/local/` (gitignored). This document uses config
> pointers only — never copy real tenant values into code or docs.

## What this is

The platform is 25 automation agents (Python subprocesses under `modules/`),
supervised by an LLM orchestrator. Every run — scheduled, dashboard-launched, or
CLI — goes through one lifecycle: trigger → routing → subprocess → stdout
capture → supervisor LLM review → a `runs` row with provenance.

```
             ┌────────────────────────── triggers ──────────────────────────┐
             │ scheduler.py (APScheduler)   dashboard Launch   CLI `run ...` │
             └───────────────┬──────────────────┬─────────────────┬─────────┘
                             ▼                  ▼                 ▼
                     office_manager.py cmd_run  (office_manager.py:94)
                             │
              direct agent key? ──no──► Router.route() → LLM intent → agent(s)
                             │                      (core/router.py:100)
                             ▼
                  history.start_run() → agent.run() subprocess → finish_run()
                             │            (stdout/stderr captured)
                             ▼
                  Supervisor.review()  (core/supervisor.py:36)
                    log_checker pre-scan → LLM review → runs row updated
                             │
                             ▼
                  runs.{status, headline, risk_level, code_version, ...}
```

## The 25-agent catalog

Derived from `config/office-config.json` (tracked template; the real tenant copy
is `config/local/office-config.json`). `cloud_run` marks eligibility to run as a
cloud job; `false` + a schedule = needs the local desktop (see Local Services).

| Key | Schedule | Purpose | cloud_run |
|---|---|---|---|
| `file_renamer` | On demand | OCR-renames PDF financial documents | yes (on-demand job `sipp-file-renamer` — reads Drive, needs no desktop) |
| `ar_checker` | Tuesday 8 AM | Reconciles PPA invoices vs QBO bank deposits | yes |
| `bank_downloader` | 10th of month, 9 AM | Downloads bank statements via headed Playwright (human MFA) | **no — desktop** |
| `cash_management` | 25th of month, 8 AM | Cash flow analysis for all solar LLCs (interactive balance fetch) | **no — desktop** |
| `ppa_invoicing` | 2nd of month, 8 AM | PPA invoicing pipeline for all LLCs | yes |
| `om_manager` | Daily 7 AM | AlsoEnergy alerts → vendor issues → triage → dispatch drafts | yes |
| `om_weekly` | Monday 8 AM | Weekly O&M Excel report, $/kW-year benchmarking | yes (rides `om_manager`'s GCP job) |
| `om_threads` | Daily 2 PM | Vendor reply thread monitoring | yes (rides `om_manager`'s GCP job) |
| `ap_checker` | Monday 8 AM | Mail AP invoice intake → classify → parse → file | yes |
| `entity_calendar` | Daily 6 AM | Filing deadline tracking → reminders (InCorp API, no browser) | yes |
| `infra_check` | Daily 6:30 AM | Health-check all external API credentials | yes |
| `storage_monitor` | Daily 7 AM | BESS asset monitoring (SOC cycling, availability) | yes |
| `bess_sizing` | On demand | BESS sizing calculator (NPV/IRR) | no (on-demand calculator only — nothing local needed) |
| `debt_register` | On demand | Amortization scheduler / payment tracker | yes |
| `tax_equity` | On demand | Partnership-flip tax equity engine | yes |
| `sale_leaseback` | On demand | Sale-leaseback accounting engine | yes |
| `dscr_monitor` | 5th of month, 8 AM | DSCR/CFADS/covenant compliance | yes |
| `reserve_manager` | 5th of month, 9 AM | Debt service reserve tracking | yes |
| `lender_packager` | On demand | Lender compliance report generation | yes |
| `pm_scheduler` | Daily 6:45 AM | PM templates → work orders → dispatch tickets | yes |
| `contract_ledger` | Daily 6 AM | Contract & obligation ledger sync | yes |
| `rec_tracker` | 9th of month, 9 AM | REC/SREC + MACRS depreciation tracker | yes |
| `curtailment_tracker` | Monthly 5th | Generation-loss detection (**record-only, never invoiced**) | yes |
| `meter_trueup` | Monthly 1st, 6:30 AM | Meter vs telemetry integrity watchdog | yes |
| `market_feed` | Daily 6 AM | CAISO day-ahead LMP → daily averages (benchmarking only) | yes |

24 agents are cloud-eligible (`om_case_agent` added 2026-11-12, riding the om-manager job;
`cash_management` 2026-12-02); 2 are not (`bank_downloader`, `bess_sizing`).
`bank_downloader` is grouped under **Local Services** in the
dashboard status matrix — grouping guarded by
`tests/unit/test_agent_run_configs.py`.

## Run lifecycle

| Stage | Where | Notes |
|---|---|---|
| Trigger | `scheduler.py:99` (`make_job`), dashboard Launch, or `office_manager.py run` | Scheduler fires `python office_manager.py run <key>` with `SIPP_UNATTENDED=1` and a 1-hour timeout (`scheduler.py:113-115`) |
| Routing | `office_manager.py:104-160` | Direct agent-key requests skip the LLM (`source: "direct"`, confidence 1.0). Natural language goes to `Router.route()`; the decision is logged to `routing_log` and the exact prompt/response to `llm_audit_log` (`db/schema_postgres.sql:587, :598`) |
| Exec guard | `office_manager.py:185` | `SIPP_DENY_AGENT_EXEC=1` refuses to execute routed agents (exit 3) — test/CI guard so a misrouted request can never run a real pipeline |
| Run start | `office_manager.py:203` | `runs` row created with `triggered_by`, `intent` |
| Subprocess | `agents/` classes wrap `modules/*/scripts/*` | stdout/stderr captured; the dashboard's `_stream_local()` runs the subprocess in a **background thread** — closing the run popup does NOT kill the agent (`tests/unit/test_run_streaming.py`; a kill-on-disconnect path once SIGKILLed an AR run mid-write) |
| Run finish | `office_manager.py:215` | returncode, stdout, stderr, duration written to `runs` |
| Supervisor review | `core/supervisor.py:36` | See below |
| Provenance | `db/schema_postgres.sql:582` | `runs.code_version` = `<sha>[-dirty]@<build_time>` — the image that produced the run. Check `/health` `.build.stale` before debugging any container failure: only `modules/` and `config/` are bind-mounted; `core/`, `dashboard/`, `scheduler.py` are baked into the image |

### Supervisor review (core/supervisor.py)

1. **Log checker pre-scan** (`supervisor.py:56`) scans full stdout/stderr for
   real bugs regardless of exit code; if it finds real bugs and rc=0, the
   *effective* returncode becomes 1 (`supervisor.py:66`).
2. **LLM review** (`llm.review_output`, `core/llm_client.py:606`) sees a single
   text blob: agent name, effective returncode, duration, stdout, stderr, plus
   the log-checker note. **The reviewing LLM sees nothing else** — which is why
   agent stdout conventions (e.g. infra_check's exit-code note) are load-bearing.
3. **Rule-engine fallback** (`supervisor.py:163`) when the LLM is unavailable.
4. **Approval** (`_determine_approval`, `supervisor.py:132`): rc must be 0, risk
   not high, no pending action items.
5. **`can_proceed`** (`supervisor.py:142`): in the monthly workflow
   (`office_manager.py cmd_monthly`), a `failure` upstream review — or `partial`
   with high risk — blocks the downstream agent. **Scope note:** this gating
   applies to the CLI monthly/multi-agent path ONLY. The dashboard `/api/execute`
   runs a single agent and the supervisor REVIEWS it but never gates/queues — a
   low review does not block the dashboard tab.

## Scheduling per runtime

The **schedule objects in office-config are the single source of truth**;
`scheduler.py::build_trigger` (`scheduler.py:133`) is the single authority on
interpreting them (`daily` / `day_of_week` / `day_of_month` / `monthly`+`day` /
`interval_minutes`; defaults: hour 7 for daily, 8 otherwise). All cloud job
lists are **derived** from `cloud_run: true`, never hand-maintained.

| Runtime | Mechanism | Derivation | Cron dialect quirks |
|---|---|---|---|
| Local (default, `DEPLOY_PROFILE=local`) | APScheduler `BlockingScheduler` in the `scheduler` container | `scheduler.py:312` registers every scheduled agent + `sub_schedules` | Runs in office-config `timezone`. Extra internal jobs: OEM sync 06:50, warehouse 07:00, KPI 07:20, KPI monthly backfill 2nd 05:00 (before PPA invoicing on the 2nd), daily digest, heartbeat file for the container healthcheck |
| GCP | Cloud Run Jobs + Cloud Scheduler | `infra/gcp/gcp_joblist.py` (`cloud_jobs:102`, `cloud_schedules:113`) | 5-field cron **in the schedule's own time_zone — no UTC shift**. `om_threads`/`om_weekly` are riders on `om_manager`'s job via `AGENT_MODULE` containerOverride (`SHARED_JOB`, gcp_joblist.py:41). Scheduler-job names have stability overrides (`:49`) |
| AWS | ECS RunTask + EventBridge Scheduler | `infra/aws/aws_joblist.py:112` | **6-field** cron, UTC with `+8` shift (owner decision, one hour of DST drift accepted); day-of-week 1=Sunday; `?` required opposite a set day field; **raises** if hour+offset crosses midnight (`aws_joblist.py:83`). No riders — each agent gets its own schedule/target |
| Azure | Container Apps Jobs | `infra/azure/joblist.py:98` | 5-field, UTC-only (same +8 shift + midnight raise). No override channel, so `om_threads`/`om_weekly` need their own Jobs with `AGENT_MODULE` set |

Deploy-profile split (`scheduler.py:79-97`): under `DEPLOY_PROFILE=cloud`, the
local scheduler **skips** every `cloud_run: true` agent (`should_skip_agent`) —
those fire from the cloud scheduler instead. Under `local` (the default) it runs
everything with a schedule. `SCRIPT_JOBS` (rag index, warehouse, OEM sync, KPI,
digest) are declared per-cloud as the scheduler.py-internal equivalents — they
are not office-config agents.

Parity guards: `tests/unit/test_gcp_joblist.py`, `test_aws_joblist.py`,
`test_azure_joblist.py` each assert derived set == config-derived eligibility.

## Local Services — the desktop agent

`bank_downloader` is `cloud_run: false` because it needs a **local interactive
runtime** (a headed browser a human can finish an MFA in), not because it is
optional. `cash_management` left this group on 2026-12-02: its SunWest balance
scrape runs headless with stored credentials and reads the emailed login code
from the mailbox, so it is the Cloud Run job `sipp-cash-management` (25th,
08:20), grouped under **Payables & Cash**. `file_renamer`
left this group on 2026-09-09 — it reads Google Drive and needs nothing local
(no browser, no stdin, no display), so it is now the on-demand Cloud Run job
`sipp-file-renamer`, grouped under **Platform**. `bess_sizing` is also
`cloud_run: false`, but only because it is an on-demand calculator; it stays in
Capital Finance. Grouping is pinned by `tests/unit/test_agent_run_configs.py`.

- `bank_downloader` drives a **headed** Chromium so a human completes bank MFA.
  `--dry-run` still opens the browser (skips only file writes); `--no-email` is
  accepted but ignored.
- "Is a human here?" is **not** "is there a stdin". The dashboard Launch button
  runs agents with no stdin while a person watches, so unattendedness comes from
  `SIPP_UNATTENDED` (set only by `scheduler.py:113` on its own subprocesses),
  falling back to "is there a display" — never `stdin.isatty()`. Unattended, the
  manual-login waits are **skipped** (Playwright reads `timeout=0` as wait
  forever); banks flagged `manual_only` skip with a named reason.
  Pinned by `tests/unit/test_bank_manual_only.py`.
- The Launch button runs agents as subprocesses of the **dashboard container**,
  which therefore needs the host X socket; `scripts/local-deploy.sh` writes
  `X11_SOCKET_DIR`/`DISPLAY` into `.env` after detecting the host.

## Incident-origin machinery (O&M)

`om.incident_tracker` is the single lifecycle engine (dispatch → quote →
approval → closeout → invoice reconciliation). An `origin` column says where a
ticket came from so non-telemetry work reuses the machinery:

| origin | Raised by | Priority from |
|---|---|---|
| `alsoenergy` (default) | `modules/om-manager/scripts/1-parse-alsoEnergy.py` | economic dispatch (kW × CF × PPA rate) |
| `vendor_email` | `6-vendor-reports.py` | LLM severity classification |
| `pm_scheduled` | `run_pm_scheduler.py` | schedule due date |

Rules that must not regress:

- **Non-generation work has no revenue at risk** — `2-triage.py` excludes
  `vendor_email`/`pm_scheduled` from the revenue refresh (a $0 revenue-at-risk
  would otherwise look like a resolved fault).
- **One open visit per (site, vendor)** (`_visit_key`): tickets group by
  `(site_id, vendor_id)` regardless of fault, day or origin; a ticket for a vendor
  with an open visit at the site becomes an add-on draft; escalations go one per
  visit; repeat vendor reports merge into the open `(site, work_category)` ticket.
- **The dispatch reviewer (LLM) only flags** wrong vendors, bad groupings and
  duplicates; it never changes a dispatch (`dispatch_review.py`).
- Site-level tickets use sentinels (`ae_inverter_name='SITE'`,
  `device_type='Site'`) and `work_category` maps to `vendor_contacts.specialty`.

**Preventive maintenance:** `pm_templates` → `pm_work_orders` → ticket →
dispatch. `applies_to` scopes a template (`''`/`all`, `region:XX`, or a
comma-separated `project_co` list) — it must actually be applied, or every
template fans out to every site (a real past bug). `pm_schedule` is the
human-facing plan.

## Hard invariants

| Invariant | Meaning | Anchor |
|---|---|---|
| **Vendor emails are drafts, never sends** | All dispatch paths call `draft_email()`; the only `send` calls target the admin address. The internal subject prefix is applied inside `MailProvider.send_message` and never in `create_draft`, so a draft structurally cannot pick it up | `tests/unit/test_mail_provider_draft_never_sends.py` (asserts the rendered subject string, not the code shape) |
| **The curtailment tracker never bills** | Writes `curtailment_events` only, never `billing_adjustments`; `deemed_revenue_usd` is an O&M prioritisation valuation, not an invoice line. Attribution would have to come from `core/monitoring/correlation.py::classify_site_drop` first | CLAUDE.md hard rule; `modules/curtailment-tracker/` |
| **`--dry-run` returns before the write** | A green dry run proves classification/routing, never the SQL — always do one live run on a narrow scope | CLAUDE.md hard rule |
| **infra_check exit codes: RED=2, YELLOW/GREEN=0** | YELLOW's zero is deliberate (a non-critical credential expiring must not block downstream agents via `can_proceed`). The convention is **printed in the run's own stdout** because that is all the reviewing LLM sees — delete the note and YELLOW runs get graded `failure/high` again | `core/infra_checks.py::CRITICAL_CHECKS` (single definition, dashboard imports it) |
| **The run popup is a viewer, not the run** | `_stream_local()` owns the subprocess in a background thread; closing the SSE stream never kills the agent | `dashboard/app.py`; `tests/unit/test_run_streaming.py` |
| **Misrouted requests fail loudly under test** | `SIPP_DENY_AGENT_EXEC=1` → exit 3 before any agent executes | `office_manager.py:185` |
| **One KPI writer** | `performance_kpi_daily` is written only by `scripts/populate_performance_kpi.py`; never add a second writer. `availability_pct` is measured uptime, never derived from actual/expected | `tests/test_kpi_populator.py` |
| **Report, never repair** | `scripts/report_ticket_identity.py` writes nothing; its name matches are exact, never fuzzy | `tests/unit/test_ticket_identity_report.py` (fails the build on INSERT/UPDATE/DELETE) |

## Where to change what

| Change | Do this |
|---|---|
| **Add an agent** | 1) Add the module under `modules/<name>/`; 2) add its entry (key, script, triggers, schedule, `cloud_run`) to `config/office-config.json` (template) and `config/local/office-config.json` (real); 3) register a class in `agents/` (`AGENT_CLASSES`); 4) add router keywords to `core/router.py::KEYWORD_MAP` and, if it needs an intent category, `core/llm_client.py::_INTENT_CATEGORIES`. Cloud jobs derive automatically from `cloud_run: true` — do not touch the joblists unless the agent needs a rider/override |
| **Change a schedule** | Edit the `schedule` object in office-config only. All four runtimes derive from it. Remember AWS/Azure shift +8 to UTC and **raise** past midnight |
| **Make an agent cloud-ineligible** | Set `cloud_run: false`; the joblist parity tests and the Local Services dashboard grouping follow automatically |
| **Change review/approval behavior** | `core/supervisor.py` (`_determine_approval`, `can_proceed`); the LLM prompt is in `core/llm_client.py::review_output` |
| **Add a scheduler-internal job** | `scheduler.py::register_jobs` for local + the per-cloud `SCRIPT_JOBS` lists (all three) |
