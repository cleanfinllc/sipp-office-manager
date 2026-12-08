# SIPP Office Manager — Complete Feature Set (v1.0)

**Product:** SIPP Office Manager — AI orchestrator for solar asset-management automation
**Reference deployment:** Your Company LLC (tenant `your-tenant`) — N LLCs / N sites
**Document date:** June 2026
**Purpose:** Exhaustive feature inventory for gap analysis against industry-standard stacks
(see [`../competitors/feature_set.md`](../competitors/feature_set.md) — enSights AI + Alectris ACTIS ERP + Raptor Maps).
The final section maps every SIPP feature onto the five IPP operational domains used in that benchmark and lists the explicit build gaps.

---

## Table of Contents

1. [Product Summary](#1-product-summary)
2. [System Architecture](#2-system-architecture)
3. [The Three Orchestrator Modes](#3-the-three-orchestrator-modes)
4. [The 11 Managed Agents — In Detail](#4-the-11-managed-agents--in-detail)
5. [Data Layer](#5-data-layer)
6. [RAG Layer (Retrieval-Augmented Generation)](#6-rag-layer-retrieval-augmented-generation)
7. [AlsoEnergy PowerTrack MCP Integration](#7-alsoenergy-powertrack-mcp-integration)
8. [Web Dashboard](#8-web-dashboard)
9. [LLM Layer](#9-llm-layer)
10. [Provider Abstraction Layer](#10-provider-abstraction-layer)
11. [Security & Identity Model](#11-security--identity-model)
12. [Deployment & Infrastructure](#12-deployment--infrastructure)
13. [Scheduling & Automation](#13-scheduling--automation)
14. [Observability, Audit & Run History](#14-observability-audit--run-history)
15. [Testing](#15-testing)
16. [Configuration Surface](#16-configuration-surface)
17. [Commercial Model](#17-commercial-model)
18. [Feature Coverage Map vs. Industry Benchmark](#18-feature-coverage-map-vs-industry-benchmark)
19. [Known Build Gaps (Gap-Analysis Seed)](#19-known-build-gaps-gap-analysis-seed)

---

## 1. Product Summary

SIPP Office Manager is a **Gemini-powered orchestrator** that supervises a fleet of automation
agents for a debt-financed solar Independent Power Producer (IPP). It replaces the
~0.5–1 FTE office/asset-manager workload for a small-to-mid DG solar portfolio.

It operates as a single natural-language entry point that routes a request to one of three
processing modes:

- **Action mode** — classify intent → select agent(s) → run them as subprocesses → AI supervisor reviews output → executive summary.
- **Analyst mode** — generate SQL → DuckDB executes Text-to-SQL across all four agent databases → synthesize a plain-English answer.
- **AE Live mode** — a LangGraph ReAct agent calls the AlsoEnergy PowerTrack MCP server (live monitoring) plus a local incident-history tool.

Surfaces:
- **CLI** — `office_manager.py` (11 commands).
- **Web dashboard** — Flask app on port 5050 (8 functional tabs + Admin + Chat).
- **Scheduler** — APScheduler (local) or Cloud Scheduler → Cloud Run Jobs (cloud), running all agents on cron.

Design principles:
- **Multi-tenant by config** — all business identity lives in `config/tenant.json`; no hardcoded names.
- **Provider-pluggable** — storage, secrets, email, and scheduler are behind ABCs; swap by config/env.
- **PostgreSQL-only** — four Cloud SQL databases; no SQLite anywhere.
- **Graceful degradation** — RAG, LLM, and supervisor layers all fall back silently if a dependency is unavailable.

---

## 2. System Architecture

### 2.1 Technology Stack

| Layer | Technology | Notes |
|---|---|---|
| LLM | Google Gemini 2.5 Flash / Pro | `google-genai` SDK (default) or any LiteLLM provider |
| Orchestration | LangGraph + LangChain | ReAct agent for AE Live mode |
| Database | PostgreSQL 15 (Cloud SQL `sipp-db`) | 4 databases, pooled via psycopg2 + `CompatibleConnection` |
| Analytics | DuckDB | Attaches all 4 Postgres DBs; cross-DB joins in one SQL statement, no ETL |
| Web | Flask + Gunicorn | Port 5050; SSE for live agent-output streaming |
| Auth | IAP (GCP) + API key + Flask session | Three-layer identity bridge |
| Vector store | pgvector (`office_manager_db`) | RAG for routing examples, SQL queries, incidents |
| File storage | Pluggable | GDrive (default GCP), GCS, S3, Local |
| Secrets | Pluggable | GCP Secret Manager (default), AWS Secrets Manager, env vars |
| IaC | Pulumi (Python) | `infra/gcp`, `infra/aws`, `infra/azure` |
| Local deploy | Docker Compose + `pgvector/pgvector:pg15` | 3 services: postgres, scheduler, dashboard |
| Containerisation | Python 3.11-slim, multi-stage | Targets: agents, dashboard, local-scheduler, local-dashboard |
| Geo clustering | scikit-learn DBSCAN + haversine | Groups 27 sites by lat/lon for Inverter Matrix |
| Schema migrations | Alembic | Per-database migration trees under `migrations/` |

### 2.2 Request Flow

```
User input (CLI or dashboard chat)
    │
    ▼
core/router.py — classify_intent()  (Gemini + RAG few-shot, keyword fallback)
    │
    ├─(action)──→ RunHistory.start_run → agents/<agent>.run() subprocess
    │             → Supervisor.review() → RunHistory.finish_run → console/SSE
    │
    ├─(analyze)─→ DataAnalyst.answer(): RAG → Gemini SQL → DuckDB → Gemini synth → RAG save
    │
    └─(ae_live)─→ AEAnalyst.answer_sync(): system prompt (sites.json + RAG incidents)
                  → MCP client (OAuth 2.1) → LangGraph ReAct (Gemini 2.5 Pro)
                  → 24 PowerTrack tools + query_om_incident_tracker
```

### 2.3 Repository Topology (high level)

```
office_manager.py          CLI entry point (11 commands)
deploy.py                  Cross-platform deployment CLI
scheduler.py               APScheduler background runner
core/                      Orchestrator brains (router, supervisor, analysts, RAG, providers)
agents/                    Subprocess wrappers (one per managed agent)
modules/<name>/scripts/    The actual agent pipelines (numbered step scripts)
dashboard/                 Flask app + single-page Jinja2 template
db/                        Schema, connection wrapper, warehouse
infra/{gcp,aws,azure}/     Pulumi IaC programs
migrations/<db>/           Alembic migration trees (4 databases)
config/                    All tenant + agent + LLM config (JSON)
```

---

## 3. The Three Orchestrator Modes

### 3.1 Action Mode (`run`)

- **Router** (`core/router.py`): Gemini classifies the request into an agent key (or set of keys),
  with a **keyword-trigger fallback** if Gemini is unavailable. Each agent declares `triggers`
  (keyword list) in `config/office-config.json`. RAG injects up to 3 past confirmed routings as few-shot examples.
- **Direct invocation**: passing an agent key verbatim (`run ar_checker --months 3`) bypasses the LLM with confidence 1.0.
- **Clarification**: router can return `requires_clarification` + a question rather than guessing.
- **Execution**: each routed agent runs as a subprocess (`agents/base_agent.py` abstract wrapper);
  returncode, stdout, stderr, and duration captured.
- **Supervisor** (`core/supervisor.py`): reviews each agent's output via Gemini (rule-based fallback),
  producing `status`, `headline`, `key_findings`, `action_required`, `action_items`, `risk_level`,
  `full_summary`, `approved`. Crashes are caught and downgraded to a deterministic review.
- **Multi-agent workflows**: `monthly` command runs the whole monthly sequence; supervisor
  `can_proceed()` gates each step on the previous step's review (stops the chain on failure).
- **Console output**: emoji-structured routing trace, per-agent review, and a workflow summary table.

### 3.2 Analyst Mode (`analyze`)

- **Engine**: `core/data_analyst.py` — DuckDB Text-to-SQL across all four live Postgres databases.
- **Flow**: RAG retrieves 2 similar `(question, SQL, answer)` triples → Gemini generates SQL from
  the question + schema description → DuckDB executes (attaching `ar`, `ap`, `om`, `office_manager`
  schemas) → Gemini synthesizes a plain-English answer → the new `(question, SQL, answer)` is saved to RAG.
- **Cross-database joins** in a single statement (e.g., PPA revenue vs. O&M cost per LLC).
- **Output**: prints generated SQL, reasoning, a formatted result table (first 50 rows), and a narrative answer.
- **No ETL** — queries are always live against the operational databases.

### 3.3 AE Live Mode (`ae`)

- **Engine**: `core/ae_analyst.py` — LangGraph `create_react_agent` loop with `ChatGoogleGenerativeAI` (Gemini 2.5 Pro).
- **Tool surface**: 24 PowerTrack MCP tools + 1 local tool (`query_om_incident_tracker`) for "yesterday"-style historical lookups.
- **System prompt** built lazily from `config/sites.json` (site roster) + 10 recent incidents (RAG).
- **Returns** `{answer, tool_trace}`; the CLI prints every tool call with a truncated args + result preview.
- See [§7](#7-alsoenergy-powertrack-mcp-integration) for the full MCP integration detail.

### 3.4 CLI Command Reference

| Command | Purpose |
|---|---|
| `run "<nl>"` / `run <agent_key> [flags]` | Route + execute (Action mode); `--dry-run` supported anywhere |
| `analyze "<question>"` | Analyst mode (DuckDB Text-to-SQL) |
| `ae "<question>"` | AE Live mode (PowerTrack MCP + Gemini ReAct) |
| `monthly [--dry-run]` | Run the full monthly workflow with gating |
| `warehouse build` / `warehouse status` | Rebuild or inspect the analytics warehouse |
| `status [--limit N]` | Recent run history + per-agent success stats |
| `schedule` | Show the monthly/weekly/daily schedule |
| `agents` | List all registered agents (name, schedule, path, description) |
| `models` | Show LLM provider + model configuration |
| `ask "<question>"` | General Gemini Q&A (no DB access) |
| `dashboard` | Start the Flask dashboard on port 5050 |

---

## 4. The 11 Managed Agents — In Detail

All agents are subprocess pipelines under `modules/<name>/scripts/`, wrapped by `agents/<name>.py`,
and declared in `config/office-config.json` (name, path, script, interpreter, description, triggers,
schedule, `cloud_run` flag, `requires_input_path`). The `cloud_run` flag governs whether the agent is
eligible for a Cloud Run Job (9 are; bank-downloader and file-renamer are local-only — they need
interactive MFA / local filesystem).

### 4.1 File Renamer — `file_renamer`
- **Schedule:** on demand (requires input path).
- **What:** OCR-renames PDF financial documents (lease invoices, bank statements, 1099s) to a standard naming convention; renames in place.
- **Script:** `modules/file-renamer/rename-workflow.py`.
- **Cloud:** local-only.

### 4.2 AR Checker — `ar_checker`
- **Schedule:** every Tuesday 8 AM (default `--months 3`). Cloud-eligible.
- **What:** reconciles PPA invoice PDFs against QuickBooks Online deposits for all project companies; produces a colour-coded Excel AR report and emails an HTML summary.
- **4-step pipeline:**
  1. `1-scan-ppa.py` — scan PPA invoice PDFs → `ar.ppa_invoices`.
  2. `2-scan-qbo.py` / `2-scan-bank.py` — pull QBO deposits (or bank-statement deposits) → `ar.bank_deposits`.
  3. `3-match-ar.py` — match invoices↔deposits (individual + grouped allocations) → `ar.ar_matches`, `ar.deposit_invoice_links` (confidence, amount delta, days-to-payment).
  4. `4-report.py` — colour-coded Excel + HTML email summary.
- **Tables:** `ppa_invoices`, `bank_deposits`, `ar_matches`, `deposit_invoice_links`, `scan_log`.

### 4.3 Bank Statement Downloader — `bank_downloader`
- **Schedule:** 10th of month, 9 AM. **Local-only** (browser MFA).
- **What:** downloads monthly bank-statement PDFs via Playwright browser automation; renames and files them; MFA handled interactively. Per-bank encrypted credential helpers (BlueVine, NBKC, Myriad, etc.).
- **Scripts:** `download-statements.py`, `rename-statements.py`, `run-monthly.py`.
- **Tables (office_manager_db):** `bank_downloads`, `bank_download_attempts` (retry/outcome log).

### 4.4 Cash Management — `cash_management`
- **Schedule:** 25th of month, 8 AM. Local (interactive balance fetch).
- **What:** monthly cash analysis for all solar LLCs to confirm funds for next month's debt/lease payments. Fetches live balances (Plaid or Playwright or manual), builds an Excel surplus/deficit report, emails a Gmail draft.
- **Scripts:** `0-plaid-setup.py`, `1-fetch-balances.py`, `2-build-report.py`, `3-email-report.py`, `fetch-sunwest-balances.py`.
- **Tables:** `cash_balances` (per LLC/account, fetch_method = manual|plaid|playwright), `cash_payments` (sale_leaseback | loan schedule, due_day).

### 4.5 PPA Invoicing — `ppa_invoicing`
- **Schedule:** 2nd of month, 8/9 AM. Cloud-eligible.
- **What:** monthly PPA invoicing pipeline. Downloads the uptime report from Gmail, processes invoice PDFs, creates per-company Gmail drafts, archives to Drive.
- **4-step pipeline:** `1-download-uptime-report.py` → `2-process-uptime-report.py` → `3-download-and-send-invoices.py` → `4-archive-invoices.py`.
- **Tables:** `invoice_drafts` (draft/sent/failed, billing_flags JSON), `invoice_archives`.

### 4.6 O&M Manager — `om_manager` (flagship agent)
- **Schedule:** daily 7 AM (+ thread scan 2 PM, weekly report Mon 8 AM as sub-schedules). Cloud-eligible.
- **Scope:** N LLCs / N sites.
- **Pipeline (`run-om-manager.py` orchestrates):**
  1. `1-parse-alsoEnergy.py` — parse AlsoEnergy inverter alerts + daily performance brief; compute capacity factor (CF) per inverter and per site.
  2. `2-triage.py` — classify faults: **Non-Working → always HIGH_PRIORITY**; **Underperforming → economic dispatch** (compares `daily_revenue_loss_usd` and `revenue_at_risk_7day_usd` against `avg_truck_roll_cost_usd` to decide whether dispatch is economically justified).
  3. `3-dispatch.py` — draft vendor dispatch emails; create Google Tasks for HIGH_PRIORITY items; assign vendor from `vendor_site_assignments`.
  4. `4-monitor-threads.py` — scan vendor reply threads for quotes / completion confirmations; update `incident_tracker` + Google Tasks; rate vendor reply quality; create approval/escalation drafts.
  5. `5-report.py` / `run-weekly-report.py` — 6-tab weekly Excel report with **$/kW-year benchmarking** (green <$15, yellow $15–30, red >$30); fetches QBO costs (`fetch-qbo-costs.py` — every page of every bank-feed payment, each (payee, expense account) pair classified once by Gemini into the O&M cost taxonomy with human overrides and a review queue; `--census` describes how the book is recorded), scans Drive/J: for new invoices (`fetch-new-invoices.py`).
- **Tables:** `site_registry`, `inverter_registry`, `incident_tracker` (rich — revenue-at-risk, truck-roll cost, vendor thread IDs, quote tracking, Google Task IDs, full-site-outage flag), `cf_daily_summary`, `vendor_contacts`, `vendor_site_assignments`, `dispatch_log` (UUID ticket per action), `invoice_history`, `om_scan_log`.
- **Differentiators:** economic-dispatch triage (revenue-at-risk vs. truck-roll cost), closed-loop vendor thread monitoring, $/kW-year benchmark thresholds.

### 4.7 O&M Weekly Report — `om_weekly`
- **Schedule:** Monday 8 AM. Cloud-eligible. (Same module as O&M Manager.)
- **What:** builds the 6-tab weekly O&M Excel report — invoice costs by LLC/vendor, $/kW-year trend, active incidents. Output archived under `reports/`.

### 4.8 O&M Thread Monitor — `om_threads`
- **Schedule:** daily 2 PM. Cloud-eligible.
- **What:** scans vendor reply threads for dispatch quotes and completion confirmations; updates `incident_tracker` and Google Tasks; sets `vendor_confirmed`, `quote_amount_usd`, `vendor_reply_quality`.

### 4.9 AP Checker — `ap_checker` (most architecturally developed agent)
- **Schedule:** Monday 8 AM. Cloud-eligible.
- **What:** accounts-payable intake from Gmail → PDF classification → Gemini parse → Google Task approval → auto-file to Drive.
- **Pipeline:**
  - **Step 1 (`step1_fetch.py`)** — Gmail fetch → **two-stage classifier**: regex pre-filter (no LLM), then `llm_classify_with_rag` (Gemini + vendor-context RAG) → invoice vs. review. `identify_vendor_for_intake()` returns `(vendor_name, vendor_match_score)`. DB insert with status `fetched` (invoice) or `review` (ambiguous).
  - **Step 2 (`step2_parse.py`)** — Gemini extracts amount, date, vendor, LLC, PO, invoice number → status `pending_approval`.
  - **Step 3** — deprecated no-op (folded into step 2).
  - **Step 4 (`step4_file.py`) — 4-level routing cascade:**
    - Level 0: `vendor_match_score ≥ 0.85` → skip Gemini *and* Drive listing (fast path).
    - Level 1: literal `vendor_map` match.
    - Level 2: RapidFuzz fuzzy `vendor_map` match.
    - Level 3: Gemini LLM folder selection.
    - Fallback: Unrouted folder.
- **Review queue / Inbox Triage:** ambiguous PDFs land in a dashboard accordion (grouped by vendor) with Promote/Dismiss, AI vendor suggestion (single + bulk ≤20), rescan, move, rename-folder, and delete actions. Every triage action is written to `ap_triage_log` with the IAP actor email.
- **Tables:** `invoices` (Gmail provenance + extracted fields + routing + lifecycle, composite unique `(gmail_message_id, attachment_filename)`), `ap_scan_log`, `ap_triage_log`.
- **Tests:** 76 unit tests (see [§15](#15-testing)).

### 4.10 Entity Calendar — `entity_calendar`
- **Schedule:** daily 6 AM. Cloud-eligible.
- **What:** scrapes `ems.incorp.com/calendar` via Playwright for entity filing deadlines (annual reports, registered-agent fees), stores events, and drafts Gmail reminders for anything due within 14 days.
- **Table:** `entity_calendar_events` (event_date, type, state, entity, reminded_at).

### 4.11 Infra Check — `infra_check`
- **Schedule:** daily 6:30 AM. Cloud-eligible.
- **What:** health-checks all external API credentials (Gemini, Gmail, AlsoEnergy, Cloud SQL, QBO, Plaid, incorp.com); writes pass/warn/fail to DB for the dashboard traffic-light display.
- **Table:** `infra_health_checks` (check_name, category, status, response_ms, error_msg, details JSONB).

---

## 5. Data Layer

### 5.1 Four Cloud SQL Databases

All on a single PostgreSQL 15 Cloud SQL instance (`sipp-db`). Local dev connects via the Cloud SQL Auth
Proxy (v2) at `127.0.0.1:15432` (`scripts/cloud-sql-proxy.py start`; `port` prints it) or the Docker Compose `postgres` service.

| DuckDB alias | Database | Key tables |
|---|---|---|
| `ar` | `ar_db` | `ppa_invoices`, `bank_deposits`, `ar_matches`, `deposit_invoice_links`, `scan_log` |
| `ap` | `ap_db` | `invoices`, `ap_scan_log`, `ap_triage_log` |
| `om` | `om_db` | `site_registry`, `inverter_registry`, `vendor_contacts`, `vendor_site_assignments`, `invoice_history`, `incident_tracker`, `cf_daily_summary`, `dispatch_log`, `om_scan_log` |
| `office_manager` | `office_manager_db` | `runs`, `routing_log`, `bank_downloads`, `bank_download_attempts`, `cash_balances`, `cash_payments`, `invoice_drafts`, `invoice_archives`, `entity_calendar_events`, `infra_health_checks`, warehouse tables, RBAC tables, `rag_documents`, `system_job_status`, `dashboard_user_prompts` |

### 5.2 Connection Pattern — `CompatibleConnection`

`db/connection.py` wraps psycopg2 with:
- `?` → `%s` and `:named` → `%(name)s` placeholder auto-conversion (so SQLite-style agent scripts work unchanged).
- Pool-backed `close()` (returns to a `ThreadedConnectionPool` rather than truly closing).
- Full context manager: `with get_connection("om") as conn:` auto-commits on exit, rolls back on exception.
- `get_connection()` **always returns PostgreSQL** — there is no SQLite path.

### 5.3 DuckDB Analytics

`core/data_analyst.py` attaches all four Postgres databases into DuckDB at query time and runs the
LLM-generated SQL. No materialization required — always live. Cross-database joins execute in one statement.

### 5.4 Warehouse Snapshot

`core/warehouse_builder.py` materializes pre-joined analytics tables in `office_manager_db`, rebuilt
daily at 7 AM by the scheduler. Used for offline snapshots/sharing — not required by `analyze`.

| Table | Description |
|---|---|
| `dim_llc` | Master LLC list + system specs |
| `fact_ppa_revenue` | Monthly PPA invoices by LLC |
| `fact_om_costs` | O&M vendor costs by LLC + month |
| `fact_ap_invoices` | AP vendor payables |
| `fact_ar_matches` | Invoice reconciliation status |
| `fact_incidents` | Equipment faults with revenue impact |
| `monthly_pnl` | PPA revenue vs O&M cost, net income per LLC per month |
| `site_summary` | Lifetime totals per LLC (revenue, cost, net, incidents) |
| `_warehouse_meta` | Last-built metadata |

### 5.5 Migrations

Alembic migration trees per database under `migrations/{ar_db,ap_db,om_db,office_manager_db}/`, with a
shared `_env_shared.py` and `0001_baseline.py` baselines. `db/schema_postgres.sql` is the authoritative
idempotent DDL (every statement `IF NOT EXISTS`, plus inline `DO $$` migration blocks for added columns).

---

## 6. RAG Layer (Retrieval-Augmented Generation)

All three orchestrator modes are augmented with retrieval. Vector store: `pgvector` on
`office_manager_db`, table `rag_documents` (`embedding vector(768)`, ivfflat cosine index, `doc_type`
index). Embeddings: Gemini `text-embedding-004` (768-dim) via `google-genai`.

| Injection point | `doc_type` | Document content | Written by |
|---|---|---|---|
| Intent routing (`router.py::classify_intent`) | `routing_example` | `"User: {request}\nIntent: {intent}"` | `router.py` after confirmed route |
| SQL generation (`data_analyst.py::_generate_sql`) | `sql_query` | `"Q: {q}\nSQL:\n{sql}\nAnswer: {a}"` | `data_analyst.py` after each run |
| AE Live system prompt (`ae_analyst.py::_build_system_prompt`) | `om_incident` | `"{site} {inverter}: {description}"` | `scripts/rag_index.py` nightly |
| Vendor knowledge | `vendor_kb` | `"Vendor: {name}\nDomain: {domain}\nFolder: {folder}"` | `scripts/rag_index.py` from AP DB |

- **Adapter:** `core/vector_store.py` (`PGVectorStore`) + `core/rag_retriever.py` (domain helpers:
  `retrieve_similar_queries`, `retrieve_recent_incidents`, `retrieve_routing_examples`).
- **Index build:** `scripts/rag_index.py --full` (initial) / `--incremental` (nightly, in scheduler).
- **Graceful degradation:** every RAG call is wrapped in try/except and returns `[]` if pgvector is
  unavailable — the system falls back to static prompts with zero user impact.
- **Configurable embedding:** changing `embed_model` in `config/llm.json` requires re-indexing.

---

## 7. AlsoEnergy PowerTrack MCP Integration

- **Server:** `https://powertrack-mcp.stem.com/` (US region), via `langchain-mcp-adapters`
  (`MultiServerMCPClient`, `streamable_http` transport).
- **Agent:** LangGraph `create_react_agent` with `ChatGoogleGenerativeAI` (Gemini 2.5 Pro, `ae_chat_model`).
- **Auth:** OAuth 2.1 + dynamic client registration (`core/mcp_oauth.py`). First use opens the browser
  to the AlsoEnergy authorization page; tokens persist in `credentials/mcp_powertrack_tokens.json`
  (chmod 0600) and refresh silently (`core/mcp_token_manager.py`).
- **Tool surface (24 MCP + 1 local):** `get_sites`, `get_site`, `get_site_alerts`, `get_site_hardware`,
  `get_site_charts`, `get_site_weather`, `get_site_images`, `get_site_equivalences`, `get_hardware`,
  `get_hardware_alerts`, `get_hardware_charts`, `get_hardware_camera_files`, `get_chart_data`,
  `get_custom_chart_data`, `get_bin_data` (v1/v2), `update_alert`, `generate_chartbuilder_link(s)`,
  `search_sites`, `get_powertrack_links/routes`, `get_version`, … + local `query_om_incident_tracker`.
- **Robustness quirks handled in code:**
  - `search_sites` returns 404 for some accounts → system prompt guides fallback to `get_sites`.
  - Two tools advertise integer enums Gemini rejects → `_sanitize_tools_for_gemini` strips them.
  - Tool errors caught by `ToolNode(handle_tool_errors=True)` so the agent can retry alternative endpoints.
- **Config:** `config/llm.json → mcp_servers.powertrack` (URL, transport, auth header/value env).

---

## 8. Web Dashboard

Flask app at `dashboard/app.py` (~2,726 lines, 50+ API endpoints), single-page Jinja2 template
`dashboard/templates/dashboard.html`. Tailwind CSS, Lucide icons, marked.js + DOMPurify for sanitized
Markdown chat rendering, SSE for live agent output. Animated splash (configurable `splash_duration_ms`).

### 8.1 Functional Tabs

| Tab | Purpose | Key endpoints |
|---|---|---|
| **Overview** | Run stats, agent roster, recent runs, LLM config, system job cards | `/api/stats`, `/api/agents`, `/api/runs`, `/api/llm`, `/api/system`, `/api/system/jobs` |
| **O&M Console** | Active incidents, revenue-at-risk, one-click vendor dispatch | `/api/om/incidents`, `/api/om/dispatch` |
| **AR Tools** | AR aging — matched/unmatched PPA invoices vs. deposits | `/api/ar/aging` |
| **Cash Mgmt** | Monthly surplus/deficit report per LLC | `/api/cash/report` |
| **AP Tools** | Invoice list, approve/retry/dismiss, review queue, reclassify, manual entry, delete | `/api/ap/invoices`, `/api/ap/approve`, `/api/ap/retry`, `/api/ap/dismiss`, `/api/ap/review-queue`, `/api/ap/review-reclassify`, `/api/ap/parse`, `/api/ap/invoice/<id>/manual-entry`, `DELETE /api/ap/invoice/<id>` |
| **AP Inbox Triage** | Vendor-grouped accordion: AI suggest (single/bulk), import, rescan, move, trash, rename folder, vendor-map editor | `/api/ap/inbox-triage`, `/api/ap/inbox-import`, `/api/ap/inbox-rescan`, `/api/ap/inbox-suggest-vendor`, `/api/ap/inbox-bulk-suggest`, `/api/ap/inbox-move`, `/api/ap/inbox-trash`, `/api/ap/inbox-rename-folder`, `/api/ap/vendor-map` |
| **Inverter Matrix** | Per-inverter CF status grid + geo-cluster view toggle | `/api/inverters`, `/api/geo-clusters` |
| **Entity Calendar** | Upcoming entity filing deadlines | `/api/entity-calendar` |
| **Infra Check** | Credential/API traffic-light health board | `/api/infra-check` |

### 8.2 Cross-cutting Surfaces

- **Chat** (`POST /api/chat`) — natural-language entry routed to action / analyze / ae_live mode (the dashboard's orchestrator front-end). Per-user quick-prompt pills (`/api/me/prompts`, stored in `dashboard_user_prompts`).
- **Execute** (`POST /api/execute/<agent_key>`) — SSE stream of agent stdout to an in-browser terminal.
- **Runs** (`/api/run/<id>`, `/run/<id>` HTML detail page, `DELETE /api/runs/delete/<id>`).
- **Auth** (`/api/auth/login`, `/login-local`, `/logout`, `/api/auth/me`, Google OAuth callback).
- **Admin / User Management** (`/api/admin/users` CRUD, role assignment `PUT .../roles`, password set, delete).
- **Health** (`/health`) — unauthenticated liveness probe for Cloud Run.

### 8.3 Geo Clustering (Inverter Matrix)

`core/geo_clustering.py` (`GeoClusteringEngine`): DBSCAN(eps=2.0°, min_samples=2, metric=haversine) over
the 27 sites' lat/lon from `config/sites.json`. Returns clusters (id, label, center, site_count, sites[])
plus an isolated-site count. The dashboard toggles between a state/CF status view and a color-coded geo-cluster view.

---

## 9. LLM Layer

- **Default backend:** `_GeminiBackend` (native `google-genai` SDK) — `gemini-2.5-flash` for routing/SQL/review/parsing; `gemini-2.5-pro` for the AE Live agent loop.
- **Pluggable:** set `llm_provider`/`llm_model` in `config/llm.json` to route through LiteLLM (OpenAI, Anthropic, Bedrock, etc.). Empty provider = Gemini native (current default).
- **Shared helper:** `core/gemini_helper.py` exposes `call_gemini_json/text/with_images` with retry +
  exponential backoff (`retries=2`); thread-safe via a `threading.Lock` serializing per-call model override on the singleton client.
- **Config keys:** `gemini_model`, `gemini_timeout`, `ae_chat_model`, `orchestrator_model`,
  `llm_provider`, `llm_model`, `embed_model`, `embed_dimensions`, token caps, `cache_site_resolutions`.

---

## 10. Provider Abstraction Layer

Every infrastructure dependency sits behind an ABC; swap by config/env with no code change per deployment.

| Provider family | Implementations | Selection |
|---|---|---|
| **Storage** (`core/providers/storage/`) | `GDriveFileStore`, `GCSFileStore`, `S3FileStore` | `config/storage.json` `backend`: `gdrive` (default) \| `gcs` \| `s3` \| `auto` (auto → GCS on Cloud Run if `GCS_BUCKET`, else Google Drive) |
| **Secrets** (`core/providers/secrets/`) | `EnvSecretsProvider`, `GCPSecretsProvider`, `AWSSecretsProvider` | `SECRETS_BACKEND` env var |
| **Email** (`core/providers/email/`) | `gmail`, `outlook` | config |
| **Scheduler** (`core/providers/scheduler/`) | `apscheduler` | config |
| **Database** (`core/providers/database/`) | `CompatibleConnection` (PostgreSQL-only) | always PG |

`GDriveFileStore` supports `list_files(recursive)`, `move()`, `makedirs()` over the Drive API.

---

## 11. Security & Identity Model

| Layer | Mechanism |
|---|---|
| Transport | HTTPS via GCP HTTPS Load Balancer + IAP |
| Identity | IAP JWT (`X-Goog-Authenticated-User-Email`) → Flask-Login; `/login` is auth-exempt but bridges the IAP header and redirects to `/` (no fallback form behind IAP) |
| API key | `X-API-Key` header / `DASHBOARD_API_KEY` env (local/non-IAP fallback) |
| Session | Flask signed cookie (SameSite=Strict, HttpOnly) |
| Authorisation | `@require_role(...)` on every route |
| **RBAC roles** | `admin` (full), `finance` (AR/Cash/AP/Calendar), `field_ops` (O&M/Inverters), `analyst` (read-only) — seeded in `dashboard_roles`; users in `dashboard_users`; mappings in `dashboard_user_roles`. New IAP users created **active but role-less**; an admin assigns roles via User Management. |
| Audit | `rbac_audit_log` (RBAC actions), `ap_triage_log` (AP triage actions, with IAP actor) |
| XSS | `markupsafe.escape()` on DB-sourced values; DOMPurify on chat Markdown |
| CSRF | SameSite=Strict cookie; no state-changing GETs; flask-wtf available |
| Rate limiting | flask-limiter |
| Argument injection | `incident_id`/`invoice_id` cast to int before subprocess use |
| Path traversal | inbox root always from server config, never request body |
| Token files | chmod 0600 after write |
| Secret hygiene | passwords read as raw bytes, stripping only a trailing `\n` (never `.strip()`), so control chars can't silently corrupt auth |
| Error responses | generic "Internal server error" (real exception logged server-side) |

---

## 12. Deployment & Infrastructure

### 12.1 Deployment CLI — `deploy.py`

Cross-platform Python CLI (Linux). Actions: `all`, `build`, `up`, `secrets`,
`verify`, `status`, `halt`, `resume`, `grants`. Per-stack/customer via Pulumi stacks.

```
python deploy.py --stack <customer> --cloud gcp --action all      # first deploy
python deploy.py --stack <customer> --cloud gcp --action build    # rebuild image
python deploy.py --stack <customer> --cloud gcp --action up       # apply infra
python deploy.py --stack <customer> --cloud gcp --action secrets  # push creds to Secret Manager
python deploy.py --stack <customer> --cloud gcp --action verify   # health check + DB access
```

### 12.2 GCP Architecture (Pulumi — `infra/gcp/__main__.py`)

```
Browser ──HTTPS──> HTTPS Load Balancer + IAP (Google sign-in, iap.httpsResourceAccessor)
                      └─> Cloud Run: sipp-dashboard (Flask+Gunicorn :5050, 2 workers)
                            ├─ Cloud SQL Auth Proxy (Unix socket) → 4 databases
                            └─ Secret Manager (SA: sipp-runner): gemini-api-key, db-password,
                               db-postgres-password, dashboard-api-key, dashboard-secret-key,
                               google-credentials, token-*, ae-credentials, mcp-powertrack-tokens, …
Cloud Scheduler (cron) ─> Cloud Run Jobs (ephemeral per run):
   om-manager 7AM · om-threads 2PM · om-weekly Mon8 · ar-checker Tue8 · ap-checker Mon8 ·
   ppa-invoicing 2nd · cash-mgmt 25th · entity-calendar 6AM · infra-check 6:30AM
   (bank-downloader + file-renamer run local-only — bank-downloader needs a browser for MFA)
Artifact Registry (sipp/dashboard, sipp/jobs) · Google Drive API · Gemini API · Cloud Storage (backups)
```

- **DB grants** are deploy-managed and restore-safe via `scripts/grant_db_access.py` (tables owned by
  `postgres`, app connects as `sipp_app`); re-run by `up`/`all`/`grants`/`verify` and after any restore.

### 12.3 Multi-cloud & Local

- **AWS** (`infra/aws/__main__.py`) — core infrastructure Pulumi program; S3 storage + AWS Secrets Manager providers.
- **Azure** (`infra/azure/__main__.py`) — Pulumi program present.
- **Local (Docker Compose)** — `docker-compose.yml`: 3 services — `postgres` (pgvector:pg15, auto-restores
  from `backups/` via `db/local-init/restore.sh`, persistent volume), `scheduler` (APScheduler + all
  agents + warehouse rebuild, mounts credentials/config/modules; files via the Google Drive API),
  `dashboard` (Flask :5050, health-checked). Runs on Linux. Quick start: `bash scripts/local-deploy.sh`
  (or `docker compose up -d --build` to run detached / auto-restart on boot).
- **Env vars** — deploy/tooling vars (`PULUMI_CONFIG_PASSPHRASE`, `GEMINI_API_KEY`, `DASHBOARD_API_KEY`,
  `AE_PASSWORD`) come from the shell or `.env.local` locally, and GCP Secret Manager in the cloud.

### 12.4 Multi-tenant Identity

`config/tenant.json` carries `tenant_id`, `company_name`, `oauth_allowed_domain`, `admin_email`,
`gcp_project_id`, `gcp_region`, `gdrive_base_folder(_id)`. Business names/domains/folders never appear in
Python source. Each customer gets a Pulumi stack (`Pulumi.<stack>.yaml`).

---

## 13. Scheduling & Automation

- **Local:** `scheduler.py` — APScheduler with all 11 agents on their declared cron + a 7 AM warehouse
  rebuild + nightly RAG incremental index. Timezone `America/New_York`. Daily digest email at 18:00.
- **Cloud:** Cloud Scheduler (cron jobs) → Cloud Run Jobs (ephemeral). 9 of 11 agents are cloud-eligible.
- **Schedule summary:**

| Cadence | Agents |
|---|---|
| Daily 6:00 | entity_calendar |
| Daily 6:30 | infra_check |
| Daily 7:00 | om_manager + warehouse rebuild |
| Daily 14:00 | om_threads |
| Mon 8:00 | ap_checker, om_weekly |
| Tue 8:00 | ar_checker |
| 2nd of month | ppa_invoicing |
| 10th of month | bank_downloader (local-only) |
| 25th of month | cash_management |
| On demand | file_renamer (local-only) |

---

## 14. Observability, Audit & Run History

- **Run tracking** (`core/run_history.py`): `runs` table — agent, trigger source, intent, args,
  start/finish, duration, returncode, status, supervisor headline/findings/action items/risk level,
  stdout/stderr tails. `status` command and Overview tab surface success rates per agent.
- **Routing log:** `routing_log` — every routing decision (request, model, routed_to, confidence,
  source, reasoning).
- **System job status:** `system_job_status` — last-run cards for Warehouse Rebuild + RAG Index.
- **Structured logging:** `structlog` (`core/logging_config.py`); daily log files under `logs/`.
- **Cloud log access:** ADC-based `scripts/tail_logs.py` reads Cloud Run logs.
- **Audit tables:** `rbac_audit_log`, `ap_triage_log`.

---

## 15. Testing

| Suite | Location | What it tests |
|---|---|---|
| AP Classifier (76 tests) | `modules/ap-checker/tests/` | regex classifier, LLM extraction, vendor ID, 4-level routing cascade, inbox reconciliation, normalisers — with 9 synthetic fixture PDFs and a golden classification map |
| Dashboard UI | `tests/test_dashboard_ui.py` | Playwright 8-tab walkthrough (requires :5050) |
| AR Checker | `tests/test_s11_fixes.py` | AR date-parsing fixes |
| Storage | `tests/storage/` | FileStore abstractions |
| GDrive | `tests/test_gdrive_access.py` | Drive API connectivity |

- CI: `.github/workflows/ci.yml`. Config: `pytest.ini`. Key patterns include mocking
  `llm_classify_with_rag` so review-expected fixtures need no Gemini call, and verifying the Level 0
  fast-path skips both Drive listing and the LLM.

---

## 16. Configuration Surface

| File | Purpose |
|---|---|
| `config/office-config.json` | Agent registry: paths, scripts, triggers, schedules, cloud_run flags |
| `config/llm.json` | LLM provider/model, embeddings, MCP servers, token caps |
| `config/tenant.json` | Per-deployment identity (tenant, OAuth domain, GCP project, Drive folder) |
| `config/sites.json` | 27-site metadata incl. lat/lon for geo clustering |
| `config/company-profile.json` | Business profile (company name etc.) |
| `config/entities.json` | LLC/entity roster |
| `config/ppa-contacts.json` | PPA billing contacts |
| `config/banks.json` | Bank portal config (downloader/cash mgmt) |
| `config/payment-schedule.json` | Debt/lease payment schedule |
| `modules/ap-checker/vendor-map.json` | AP vendor→folder routing map |
| `config/vendors.json` | O&M vendor roster |
| `config/monitoring.json` | Monitoring config |
| `config/plaid-config.json` | Plaid integration config |
| `config/storage.json` | Storage provider selection |
| `config/examples/` | Templated examples for every config file (new-tenant onboarding) |

---

## 17. Commercial Model

Positioned as **OaaS (Office-as-a-Service)** for small/mid solar IPPs — a managed service, not pure SaaS.

- **Cost floor per tenant:** Cloud SQL + Cloud Run + Gemini + LB/IAP ≈ $300–600/mo, plus onboarding labor.
- **Recommended pricing (workload scales with sites/LLCs, not kW):** base platform $1,000–1,500/mo +
  $50–100/site/mo + $100–200/LLC/mo + $5–15k one-time onboarding.
- **Reference portfolio sanity check** (27 sites / 8 LLCs / 9.4 MW): ≈ $4,500/mo ≈ $54k/yr ≈ **$5.70/kW-yr**
  — roughly half the cost of the FTE it replaces, below manual asset-management firms, ~70%+ gross margin.
- **Benchmark context:** NREL ATB commercial PV admin/asset-management slice ≈ $3/kW-yr; third-party AM
  firms ≈ $2–6/kW-yr (largely manual); DIY = 0.5–1 FTE at $40–80k/yr loaded.
- **Pitch:** *"half the cost, none of the hiring."*

(Source: `business-economics/oaas-pricing-model.md`.)

---

## 18. Feature Coverage Map vs. Industry Benchmark

Mapped onto the **five IPP operational domains** from `../competitors/feature_set.md` (Stack A =
enSights AI + Alectris ACTIS ERP + Raptor Maps). Legend: ✅ native · 🟡 partial · ❌ absent.

### Domain 1 — PPA Automated Invoicing
| Sub-feature | SIPP | Notes |
|---|---|---|
| PPA invoice generation pipeline | ✅ | `ppa_invoicing` agent — uptime report → drafts → archive |
| Per-company Gmail drafts + archive | ✅ | `invoice_drafts`, `invoice_archives` |
| Invoice status tracking (draft/sent/failed) | ✅ | `invoice_drafts.status` |
| Escalating / tiered / volumetric rate logic | 🟡 | flat `ppa_rate_per_kwh` per LLC; no escalation/tier engine |
| Curtailment adjustment in billing | ❌ | not modeled |
| Revenue vs. expected variance | 🟡 | warehouse `monthly_pnl`; no P50/P90 baseline |

### Domain 2 — O&M Dispatch & Ticket Management
| Sub-feature | SIPP | Notes |
|---|---|---|
| Alert ingestion (AlsoEnergy) | ✅ | parse alerts + CF brief |
| Auto-triage with **economic dispatch** | ✅ | revenue-at-risk vs. truck-roll cost — a genuine differentiator |
| Vendor dispatch drafts + Google Tasks | ✅ | `3-dispatch.py`, `dispatch_log` |
| Closed-loop vendor thread monitoring (quotes/completion) | ✅ | `4-monitor-threads.py`, vendor reply quality |
| Incident tracker with $ at risk | ✅ | `incident_tracker` rich schema |
| $/kW-year benchmarking | ✅ | weekly report, green/yellow/red thresholds |
| Technician assignment by skill/specialization | ❌ | vendor-level only, no skill matching |
| Spare-parts inventory | ❌ | — |
| Technician training/certification tracking | ❌ | — |
| Field mobile app (offline) | ❌ | dashboard is desktop web only |
| SLA timers / violation alerts | 🟡 | thread monitoring, but no formal SLA clock |
| Warranty claims automation | ❌ | — |

### Domain 3 — Fleet Monitoring (AlsoEnergy + 3rd-party)
| Sub-feature | SIPP | Notes |
|---|---|---|
| AlsoEnergy PowerTrack live integration | ✅ | MCP, 24 tools, OAuth 2.1 |
| Natural-language live monitoring (AE Live) | ✅ | LangGraph ReAct agent — a differentiator |
| Inverter-level CF status grid | ✅ | Inverter Matrix tab |
| Geo-clustering of sites | ✅ | DBSCAN haversine |
| Multi-OEM connectors (SolarEdge/Huawei/Sungrow/SMA/Fronius/Enphase) | ❌ | AlsoEnergy only |
| Weather/irradiance enrichment | 🟡 | `get_site_weather` via MCP; not fused into analytics |
| Digital twin / site reconstruction | ❌ | flat registry, no twin |
| AI false-positive alert reduction | ❌ | pass-through of AE alerts |
| Drone / aerial thermal analytics | ❌ | — |

### Domain 4 — AP & AR Management
| Sub-feature | SIPP | Notes |
|---|---|---|
| AR reconciliation (PPA invoice ↔ QBO deposits) | ✅ | `ar_checker`, confidence + grouped allocations |
| AP intake → classify → parse → file | ✅ | `ap_checker`, 2-stage classifier + 4-level routing |
| AP review queue / inbox triage UI | ✅ | dashboard accordion + AI vendor suggest |
| QuickBooks Online integration | ✅ | deposits (AR) + costs (O&M) |
| Cost aggregation from O&M activities | ✅ | `invoice_history`, `fact_om_costs` |
| Budget vs. actual tracking | ❌ | no budget module |
| Three-way PO matching | ❌ | PO captured, not matched to receipts |
| Payment execution / automation | ❌ | drafts + tasks only; no payment run |
| Timesheet / labor cost capture | ❌ | — |
| Multi-SPV cost allocation | 🟡 | per-LLC, no shared-cost allocation engine |

### Domain 5 — Cash Flow & Debt Service (DSCR)
| Sub-feature | SIPP | Notes |
|---|---|---|
| Live cash-flow / surplus-deficit analysis | ✅ | `cash_management`, `cash_balances`/`cash_payments` |
| Debt/lease payment scheduling | ✅ | `cash_payments` (sale_leaseback/loan) |
| Bank balance fetch (Plaid/Playwright/manual) | ✅ | multi-method |
| Monthly P&L per LLC | ✅ | warehouse `monthly_pnl`, `site_summary` |
| **DSCR computation** | ❌ | not calculated |
| IRR tracking | ❌ | — |
| Loan amortization / balance tracking | 🟡 | payment schedule only, no amortization/balance |
| Debt covenant compliance | ❌ | — |
| Reserve account monitoring | ❌ | — |
| Lender/investor report packs | 🟡 | Excel reports + digest; no lender-template pack |
| Insurance claims management | ❌ | — |
| Business plan / scenario modeling | ❌ | — |

### Cross-cutting capabilities SIPP has that the benchmark stacks describe less directly
- **Natural-language orchestrator** over all tools (Action/Analyst/AE Live) with AI supervisor review.
- **Text-to-SQL analytics** across all operational data, live, with RAG-improved generation.
- **Entity-filing calendar** automation (annual reports, registered-agent fees) — `entity_calendar`.
- **Credential health board** (`infra_check`) — traffic-light status for every external dependency.
- **Provider-pluggable, multi-cloud, multi-tenant** architecture at a fraction of the stack cost.

---

## 19. Known Build Gaps (Gap-Analysis Seed)

Candidate modules to design/build to reach feature parity for a low-cost product. Ordered roughly by
leverage for a debt-financed DG IPP.

1. **DSCR / Debt-Service module** — loan amortization + balance tracking, DSCR & IRR computation,
   covenant tests, reserve-account monitoring. *(Domain 5 — the largest single gap; ACTIS's core.)*
2. **Lender / investor reporting pack** — SPV-level financial statements, covenant status, P50/P90
   variance, one-click PDF/XLS templates per lender.
3. **PPA billing engine upgrade** — escalating/tiered/volumetric rate logic, curtailment adjustments,
   meter-grade revenue validation.
4. **Budget vs. actual + multi-SPV cost allocation** — budget module, shared-cost allocation, timesheet/labor capture.
5. **AP payment execution** — three-way PO matching and payment-run automation (or deeper QBO/NetSuite write-back).
6. **O&M field layer** — formal SLA timers/violation alerts, technician skill matching, spare-parts
   inventory, certification tracking, and an offline-capable field mobile app.
7. **Multi-OEM monitoring connectors** — SolarEdge, Huawei, Sungrow, SMA, Fronius, Enphase beyond AlsoEnergy;
   weather/irradiance fusion into analytics.
8. **AI alert-quality layer** — false-positive reduction on raw inverter alerts (vs. current pass-through).
9. **Digital twin & aerial/thermal analytics** — drone inspection ingestion, warranty-claims automation
   (the Raptor Maps domain) — likely a partner/integration rather than build.
10. **Insurance claims + contract/obligation intelligence** — claims tracking, contract milestone alerts,
    warranty timeframe management.

> The mid-market benchmark (Stack A) runs **~$85k–250k/yr** across three vendors. SIPP's reference
> economics (~$54k/yr / $5.70/kW-yr for a 9.4 MW portfolio) leave substantial room to build the
> highest-leverage gaps above (DSCR, lender reporting, billing engine) and still undercut the stack —
> the explicit "low-cost product" thesis.

---

*Generated from the v1.0 codebase: `office_manager.py`, `core/`, `agents/`, `modules/`, `dashboard/`,
`db/schema_postgres.sql`, `config/`, `infra/`, `ARCHITECTURE.md`, and `business-economics/oaas-pricing-model.md`.*
