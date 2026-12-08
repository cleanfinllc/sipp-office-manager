# Architecture

## System Overview

SIPP Office Manager is a multi-agent orchestration platform for solar asset management.
It deploys to GCP, AWS or Azure (all three live-verified — see
[MULTI_CLOUD.md](MULTI_CLOUD.md)) or runs locally via Docker Compose, and exposes a
Flask dashboard on port 5050. **Since the W5 cutover (2026-08-14) this tenant's
production is the GCP leg** (Cloud Run + Cloud SQL behind an IAP load balancer); the
local compose stack runs only `bank_downloader` (Local Services) + bess_sizing under
`DEPLOY_PROFILE=cloud` and serves as the DR/dev copy.

Three processing modes:

| Mode | Trigger | What happens |
|---|---|---|
| **Action** | "run the AR check" | Gemini classifies intent → selects agent(s) → subprocess → Supervisor review |
| **Analyst** | "what was PPA revenue in Jan?" | Gemini generates SQL → DuckDB executes across all live DBs → synthesized answer |
| **AE Live** | "check Entity4 inverter" | LangGraph ReAct agent → PowerTrack MCP (24 tools) + local incident_tracker tool |

---

## Technology Stack

| Layer | Technology | Notes |
|---|---|---|
| **LLM** | Google Gemini 2.5 Flash/Pro | Via `google-genai` SDK (default) or any LiteLLM provider |
| **Orchestration** | LangGraph + LangChain | ReAct agent for AE Live mode |
| **Database** | PostgreSQL 15 (Cloud SQL) | 5 databases; pooled via psycopg2 + `CompatibleConnection` |
| **Analytics** | DuckDB | Attaches all 5 Postgres DBs; enables cross-DB joins in one SQL |
| **Web** | Flask + Gunicorn | Port 5050; 15 tabs (Admin is admin-only) + Chat panel; SSE for agent output streaming |
| **Auth** | IAP (GCP) + API Key + Flask session | Three-layer: IAP JWT → X-API-Key header → session cookie |
| **Vector store** | pgvector (office_manager_db) | RAG for routing examples, SQL queries, incident descriptions |
| **File storage** | Pluggable provider | GDrive (default GCP), GCS, S3, Local |
| **Secrets** | Pluggable provider | GCP Secret Manager (default), AWS, env vars |
| **IaC** | Pulumi Python | `infra/gcp/__main__.py`, `infra/aws/__main__.py` |
| **Local deploy** | Docker Compose + pgvector:pg15 | `docker-compose.yml` — 3 services: postgres, scheduler, dashboard |
| **Containerisation** | Python 3.11-slim multi-stage | `Dockerfile` targets: agents, dashboard, local-scheduler, local-dashboard |
| **Geo clustering** | scikit-learn DBSCAN + haversine | Groups 27 sites by lat/lon proximity for Inverter Matrix |

---

## Request Flow

```
User input (CLI or dashboard chat)
    │
    ▼
core/router.py — classify_intent()
    ├── Gemini: "action" | "analyze_*" | "ae_live"  (+ RAG few-shot examples)
    └── Keyword fallback if Gemini unavailable
    │
    ├─(action)──────────────────────────────────────────────────────────────────────┐
    │   RunHistory.start_run()                                                       │
    │   agents/<agent>.run() → subprocess: modules/<name>/scripts/run-*.py          │
    │   Supervisor.review() → Gemini or rule-based heuristics                       │
    │   RunHistory.finish_run() + update_review()                                   │
    │   Console / SSE stream to dashboard                                            │
    │                                                                                │
    ├─(analyze)─────────────────────────────────────────────────────────────────────┤
    │   DataAnalyst.answer()                                                         │
    │     ├── RAG: retrieve 2 similar past (Q, SQL, answer) triples                 │
    │     ├── Gemini: generate SQL from question + schema description                │
    │     ├── DuckDB: execute SQL across attached Postgres schemas                  │
    │     ├── Gemini: synthesize plain-English answer                               │
    │     └── RAG: save (question, SQL, answer) for future retrieval                │
    │                                                                                │
    └─(ae_live)──────────────────────────────────────────────────────────────────────
        AEAnalyst.answer_sync()
          ├── Build system prompt (lazy, reads config/sites.json + RAG incidents)
          ├── MultiServerMCPClient → powertrack-mcp.stem.com (OAuth 2.1)
          ├── LangGraph create_react_agent (Gemini 2.5 Pro)
          │     24 PowerTrack MCP tools + query_om_incident_tracker local tool
          └── Returns {answer, tool_trace}
```

---

## Data Layer

### PostgreSQL Databases (Cloud SQL `sipp-db`)

All five databases run on a single Cloud SQL instance. Local development connects via
`scripts/cloud-sql-proxy.py start` (Cloud SQL Auth Proxy on 127.0.0.1:15432, never 5432) or the
Docker Compose `postgres` service (pgvector:pg15, port 5432).

| Schema alias | Database | Key tables |
|---|---|---|
| `ar` | `ar_db` | `ppa_invoices`, `bank_deposits`, `ar_matches`, `deposit_invoice_links` |
| `ap` | `ap_db` | `invoices` (status: fetched/parsed/pending_approval/approved/filed/unrouted/review/error/dismissed) |
| `om` | `om_db` | `site_registry`, `inverter_registry`, `incident_tracker`, `invoice_history`, `cf_daily_summary`, `vendor_contacts`, `dispatch_log` |
| `office_manager` | `office_manager_db` | `runs`, `routing_log`, `cash_balances`, `cash_payments`, `rag_documents`, `infra_health_checks`, `entity_calendar_events`, `ap_triage_log` |

### Connection Pattern

`db/connection.py` provides `CompatibleConnection` — a psycopg2 wrapper with:
- `?` → `%s` placeholder auto-conversion (sqlite3 compatibility for agent scripts)
- `:named` → `%(name)s` named parameter support
- Pool-backed `close()` (returns connection to `ThreadedConnectionPool`, not actual close)
- Full context manager: `with get_connection("om") as conn:` auto-commits on exit, rolls back on exception

All dashboard endpoints use the context manager form to guarantee connection return on exception.

### DuckDB Analytics

`core/data_analyst.py` attaches all five databases into DuckDB at query time — no ETL, always live:

```sql
-- Cross-database join in a single statement:
SELECT p.project_co,
       SUM(p.total_amount)   AS ppa_revenue,
       SUM(c.amount_usd)     AS om_cost
FROM   ar.ppa_invoices p
LEFT JOIN om.invoice_history c ON p.project_co = c.project_co
GROUP BY p.project_co;
```

---

## Provider Pattern

All infrastructure dependencies are behind ABCs. Swap implementations via config or env — no code changes per deployment.

```
core/providers/
    ├── storage/
    │   ├── base.py       ← FileStore ABC
    │   ├── gdrive.py     ← GDriveFileStore  (default — all agents)
    │   ├── gcs.py        ← GCSFileStore     (Cloud Run)
    │   ├── s3.py         ← S3FileStore      (AWS)
    │   └── factory.py    ← backend: gdrive (default) | gcs | s3 | auto
    │                        (auto → GCS on Cloud Run if GCS_BUCKET, else Google Drive)
    │
    ├── secrets/
    │   ├── base.py       ← SecretsProvider ABC
    │   ├── env.py        ← EnvSecretsProvider   (local / Docker)
    │   ├── gcp.py        ← GCPSecretsProvider   (Cloud Run default)
    │   ├── aws.py        ← AWSSecretsProvider   (AWS)
    │   └── factory.py    ← SECRETS_BACKEND env var selects provider
    │
    └── database/
        └── connection.py ← CompatibleConnection (PostgreSQL-only)
```

### Google Auth (added 2026-07-31)

Gmail and Drive share one credential strategy, selected by `gmail_auth` /
`drive_auth` in tenant config:

```
core/
    ├── google_oauth.py       ← consent flow: WSL2 manual paste, refuses to
    │                            prompt without a TTY (containers, schedulers)
    ├── google_delegation.py  ← service account + with_subject impersonation
    │                            (no refresh token exists, so none can expire)
    └── browser.py            ← daemon-thread browser launch; webbrowser.open()
                                 blocks on WSL until the browser is closed
```

Every Gmail consumer funnels through `core/providers/email/gmail.py::_build_service`
— one place decides OAuth vs delegation. Drive follows via
`core/providers/storage/gdrive.py`, where impersonation also solves the
`storageQuotaExceeded` failure a non-impersonating service account hits.

Providers that rotate refresh tokens (Enphase, Tesla) persist them through
`core/providers/monitoring/local_overlay.py`, which reads *store → seed → env* and
writes to a location that is writable inside containers.

### LLM Backends (`config/llm.json`)

| `llm_provider` | Backend | Notes |
|---|---|---|
| `""` (empty) | `_GeminiBackend` | google-genai SDK, default, lowest latency |
| `"openai"` | `_LiteLLMBackend` | `llm_model: "openai/gpt-4o"` |
| `"anthropic"` | `_LiteLLMBackend` | `llm_model: "anthropic/claude-opus-4-8"` |
| `"bedrock"` | `_LiteLLMBackend` | `llm_model: "bedrock/anthropic.claude-opus-4"` |

`core/gemini_helper.py` is the shared entry point. All three public functions (`call_gemini_json`, `call_gemini_text`, `call_gemini_with_images`) are thread-safe — a `threading.Lock` serialises the per-call model override on the shared singleton client.

---

## Security Model

| Layer | Mechanism |
|---|---|
| Transport | HTTPS (GCP HTTPS Load Balancer + IAP) |
| Identity | IAP JWT (`X-Goog-Authenticated-User-Email`) → Flask-Login. `/login` is auth-exempt but bridges the IAP header → redirects to `/` (no fallback form behind IAP) |
| API key | `X-API-Key` header or `DASHBOARD_API_KEY` env var |
| Session | Flask signed session cookie (SameSite=Strict, HttpOnly) |
| Authorisation | `@require_role("admin", "finance", …)` decorator on every route |
| XSS | `markupsafe.escape()` on all DB-sourced values rendered in HTML |
| CSRF | SameSite=Strict session cookie; no state-changing GETs |
| Argument injection | `incident_id` / `invoice_id` cast to `int` before subprocess use |
| Path traversal | `inbox_root` always loaded from server config, never from request body |
| Token files | `chmod 0o600` after write (`core/mcp_oauth.py`) |
| Error responses | Generic "Internal server error" (real exception logged server-side) |

---

## Dashboard

Flask app at `dashboard/app.py` (~3,900 lines). Served by Gunicorn in Cloud Run,
via local Docker (`docker compose up -d dashboard`) locally.

### App shell, sections and their API endpoints

The UI is an app shell: a fixed **grouped left sidebar** (Operations / Finance /
Platform) + a slim sticky topbar with the current page title; the sidebar collapses
off-canvas on mobile. 15 sections: Overview · **Operations** (O&M Console, O&M Field,
Performance) · **Devices** (Inverter Matrix, Storage) · **Finance** (AR Tools, AP Tools,
Cash Mgmt, Billing, Capital & Finance, Contracts) · **Platform** (Entity Calendar,
Infra Check, Admin). The **status-matrix pattern** (colored squares → hover callout →
click detail modal) is used in three places: Overview agents, O&M Console incidents
(modal carries Dispatch/Re-draft/Close actions via a null-button-tolerant `omAction`),
and Storage BESS assets (color from status + SOH vs warranty floor; modal links to the
Daily Summary sub-tab). RBAC-gated sections (O&M Field, Performance, Billing, Capital & Finance,
Contracts, Admin) are hidden from the sidebar unless the user holds an allowed role
(`TAB_ROLES` map). The Overview is a KPI strip + an **agent status matrix** —
Inverter-Matrix-style colored squares (green/red/yellow/blue/gray) grouped by domain
with per-group failing chips; hovering a square shows a dynamic callout (name,
description, schedule, last run) and clicking opens a detail modal with the run
history (`GET /api/runs/<agent_key>`, rows link to `/run/<id>`) and an RBAC-gated
▶ Run button — plus the "Ask the Orchestrator" chat as the wide primary panel (sticky). AP Tools has sub-tabs (AP Invoices · AP Inbox
Triage · AP Vendor Editor); Capital & Finance, O&M Field, Billing, Performance and
Storage also use sub-tabs. The table below also maps non-tab endpoint groups
(Auth, Execute, Runs).

| Tab | Key endpoints |
|---|---|
| Overview | `GET /api/stats`, `GET /api/agents`, `GET /api/runs`, `GET /api/llm` |
| O&M Console | `GET /api/om/incidents`, `POST /api/om/dispatch` |
| AR Tools | `GET /api/ar/aging` |
| Cash Mgmt | `GET /api/cash/report` |
| AP Tools | `GET /api/ap/invoices`, `POST /api/ap/approve`, `POST /api/ap/retry`, `POST /api/ap/dismiss`, `GET /api/ap/review-queue`, `POST /api/ap/review-reclassify`, `DELETE /api/ap/invoice/<id>` |
| AP Inbox Triage | `GET /api/ap/inbox-triage`, `POST /api/ap/inbox-rescan`, `POST /api/ap/inbox-suggest-vendor`, `POST /api/ap/inbox-bulk-suggest`, `POST /api/ap/inbox-move`, `POST /api/ap/inbox-rename-folder` |
| Inverter Matrix | `GET /api/inverters`, `GET /api/geo-clusters` |
| Entity Calendar | `GET /api/entity-calendar` |
| Infra Check | `GET /api/infra-check` |
| Auth | `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me` |
| Admin | `GET /api/admin/users`, `POST /api/admin/users`, `PUT /api/admin/users/<id>`, `DELETE /api/admin/users/<id>` |
| Chat | `POST /api/chat` — routes to action / analyze / ae_live mode |
| Execute | `POST /api/execute/<agent_key>` — SSE stream of agent stdout |
| Runs | `GET /api/run/<id>`, `GET /run/<id>` (HTML detail page), `DELETE /api/runs/delete/<id>` |

### Frontend

Single Jinja2 template at `dashboard/templates/dashboard.html` (~4,600 lines).

- **App shell** — fixed grouped sidebar (`#sidebar`, `.nav-item`) + sticky topbar
  (`#topbar`, live `#page-title`); `switchTab()` drives section visibility and the
  active nav state; off-canvas + backdrop on <1024px (`toggleSidebar()`)
- **Tailwind CSS (pre-built)** — compiled at Docker build time, Enterprise Dark palette
- **Lucide icons** — `lucide.createIcons()` called at every dynamic render point
- **marked.js + DOMPurify** — AI chat responses rendered as sanitised Markdown
- **SSE** — agent run output streamed via `EventSource` to `#run-output` terminal

---

## AP Checker Pipeline

```
Gmail Inbox
    │
Step 1: step1_fetch.py
    ├── Regex pre-filter (no LLM)                        → invoice / review
    ├── LLM classifier (call_gemini_json, RAG context)   → invoice / review
    ├── identify_vendor_for_intake()                      → vendor_name + vendor_match_score
    └── DB INSERT (status='fetched' or 'review')
    │
Step 2: step2_parse.py
    └── Gemini extracts: amount, date, vendor, LLC, PO, invoice_number
        Sets status='pending_approval'
    │
Step 4: step4_file.py (step 3 is a deprecated no-op)
    ├── Level 0: vendor_match_score ≥ 0.85 → skip Gemini and Drive list (fast path)
    ├── Level 1: vendor_map literal match
    ├── Level 2: RapidFuzz fuzzy match
    ├── Level 3: Gemini LLM folder selection
    └── Fallback: Unrouted folder
```

| Design decision | Rationale |
|---|---|
| `(gmail_message_id, attachment_filename)` composite UNIQUE | One email → multiple PDF attachments |
| `vendor_match_score` at intake | Enables Level 0 fast-path (saves 1 Gemini + 1 Drive API call) |
| Review-status PDFs tracked in DB | Powers AP Inbox Triage accordion with Promote/Dismiss |
| `ap_triage_log` audit table | All triage actions recorded with IAP actor email |
| Gemini retry (retries=2, exponential backoff) | Handles 5xx / rate-limit gracefully |

---

## Geo Clustering (Inverter Matrix)

```
config/sites.json (latitude + longitude for all 27 sites)
    │
core/geo_clustering.py — GeoClusteringEngine
    ├── DBSCAN(eps=2.0°, min_samples=2, metric=haversine)
    ├── Isolated sites (noise points) labeled separately
    └── cluster_id, label, center_lat/lon, site_count, sites[]
    │
GET /api/geo-clusters
    └── Returns {clusters: [...], isolated_count: N}
    │
dashboard/templates/dashboard.html
    ├── toggleInverterView() — state view ↔ geo cluster view toggle
    └── loadGeoClusterView() — color-coded cluster cards with per-site inverter status
```

---

## RAG Layer

Three injection points augment every orchestrator mode with retrieved context:

| Injection point | Collection | Documents | Written by |
|---|---|---|---|
| Intent routing | `routing_example` | `"User: {request}\nIntent: {intent}"` | `router.py` after confirmed route |
| SQL generation | `sql_query` | `"Q: {q}\nSQL:\n{sql}\nAnswer: {a}"` | `data_analyst.py` after each run |
| AE Live system prompt | `om_incident` | `"{site} {inverter}: {description}"` | `scripts/rag_index.py` nightly |

Vector store: `pgvector` extension on `office_manager_db`, `rag_documents` table.
Embedding model: `text-embedding-004` (768-dim) via `google-genai` SDK.
All RAG calls are wrapped in try/except — degrade silently to static prompts if pgvector is unavailable.

---

## GCP Deployment

```
User browser
    │ HTTPS  (custom domain → reserved static IP sipp-dashboard-ip — the DNS
    │         anchor: top-level Pulumi resource, protect=True, never recreated)
    ▼
HTTPS Load Balancer + Identity-Aware Proxy (IAP)
    │ Google sign-in → roles/iap.httpsResourceAccessor check
    │ (programmatic access: ID token with audience sipp:iapProgrammaticClientId,
    │  allowlisted in the backend's programmaticClients; IAP's service agent
    │  holds run.invoker on the service — without it every admitted request 403s)
    ▼
Cloud Run: sipp-dashboard (Flask :5050, internal-LB ingress, 1Gi)
    │
    ├── Cloud SQL Auth Proxy (Unix socket)
    │       → om_db / ar_db / ap_db / office_manager_db / finance_db
    │
    └── Secret Manager (service account: sipp-runner) — 30 secrets;
            containers created by Pulumi, versions ONLY by deploy.py secrets

Cloud Scheduler (24 triggers, DERIVED from config/office-config.json via
infra/gcp/gcp_joblist.py — never a hand-maintained table)
    → Cloud Run Jobs (27: 20 agent jobs + 7 script jobs, ephemeral per run)
    (om_threads / om_weekly ride sipp-om-manager via AGENT_MODULE override;
     bank_downloader / cash_management stay local — MFA / desktop required;
     file_renamer runs as the on-demand job sipp-file-renamer, no trigger;
     bess_sizing is an on-demand local calculator)

Google Drive API   — file storage for all agents (Invoices/, Financial Statements/, …)
Gemini API         — gemini-2.5-flash (routing, SQL, review, parsing)
                     gemini-2.5-pro   (AE Live agent loop)
Cloud Storage      — config backups (not primary file storage)
Artifact Registry  — Docker images (sipp/dashboard, sipp/jobs)
```

Deployment is managed by `deploy.py` (Python CLI) or `infra/gcp/__main__.py` (Pulumi).
See [DEPLOYMENT.md](DEPLOYMENT.md) for step-by-step instructions.

---

## Local Deployment (Docker Compose)

> Post-W5 this stack is the **DR/dev copy + Local Services host**, not
> production. With `COMPOSE_PROFILES=cloud` + `DB_CONTAINER_HOST=cloudsql-proxy`
> in `.env` (gitignored), the scheduler/dashboard containers write to CLOUD SQL
> through the sidecar; without those keys a fresh tenant gets the classic
> all-local behavior.

```
docker-compose.yml
    │
    ├── postgres        (pgvector/pgvector:pg15)
    │       Published on 127.0.0.1:15433; auto-restores from backups/ via
    │       db/local-init/restore.sh. DR/dev copy after the cutover.
    │
    ├── cloudsql-proxy  (profiles: ["cloud"] — cutover deployments only)
    │       Cloud SQL Auth Proxy sidecar; the service-account key mounted
    │       from the host as a plain distro path — Docker Desktop 29+ rejects
    │       the \\wsl.localhost share form the 2026-08 Desktop required
    │       (runs as root to read a mode-600 file)
    │
    ├── scheduler       (sipp-local-scheduler target)
    │       APScheduler; under DEPLOY_PROFILE=cloud registers ONLY the
    │       bank_downloader + bess_sizing (cloud-eligible agents are skipped —
    │       Cloud Scheduler fires them)
    │
    └── dashboard       (sipp-local-dashboard target)
            Flask on port 5050; Launch surface for Local Services
            (agents run as its subprocesses; needs the host X socket)
```

Quick start:
```bash
cp .env.local.example .env.local   # fill in GEMINI_API_KEY
bash scripts/local-deploy.sh       # build + start all services
# Dashboard at http://localhost:5050
```

---

## Key Files

| File | Purpose |
|---|---|
| `office_manager.py` | CLI entry point — `run`, `analyze`, `ae`, `warehouse`, `status` |
| `dashboard/app.py` | Flask dashboard (~3,900 lines, 15 sidebar sections, 80+ API endpoints) |
| `dashboard/templates/dashboard.html` | Single-page Jinja2 template (~4,600 lines, sidebar app shell) |
| `core/router.py` | Intent classification (Gemini + keyword fallback + RAG) |
| `core/supervisor.py` | Agent output review (Gemini + rule-based fallback) |
| `core/data_analyst.py` | DuckDB Text-to-SQL engine |
| `core/ae_analyst.py` | LangGraph ReAct agent + PowerTrack MCP |
| `core/gemini_helper.py` | Thread-safe shared LLM helper (all call sites) |
| `core/run_history.py` | Run tracking — Cloud SQL `runs` + `routing_log` tables |
| `core/geo_clustering.py` | DBSCAN geographic clustering for Inverter Matrix |
| `core/mcp_oauth.py` | Generic OAuth 2.1 + DCR for MCP servers |
| `core/vector_store.py` | PGVectorStore — pgvector embeddings |
| `db/connection.py` | `CompatibleConnection` — pooled PostgreSQL, context manager |
| `db/schema_postgres.sql` | Authoritative DDL for all five databases |
| `config/llm.json` | LLM provider, model, embed model, MCP server config |
| `config/tenant.json` | Per-deployment identity (tenant_id, OAuth domain, Drive folder) |
| `config/sites.json` | 27-site metadata with lat/lon for geo clustering |
| `deploy.py` | Cross-platform (Linux) deployment CLI |
| `infra/gcp/__main__.py` | Pulumi GCP program — complete infrastructure |
| `infra/aws/__main__.py` | Pulumi AWS program — core infrastructure |
