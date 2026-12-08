# SIPP Office Manager — Technology Stack

Reference for keeping a sibling project consistent. Pins reflect `requirements.txt` floors
and Dockerfile ARGs as of June 2026.

## Language & Runtime
- **Python 3.11.9** (pinned in Dockerfile `ARG PYTHON_VERSION`)
- **Node 20** — build-time only (compiles Tailwind CSS; never in the Python runtime image)

## Web / Application Layer
- **Flask ≥3.0** — web framework (server-rendered, not an API-only service)
- **Gunicorn ≥21.2** — production WSGI server
- **flask-login ≥0.6.3** — session auth
- **flask-dance ≥7.0** — OAuth (Google sign-in)
- **flask-cors ≥4.0**, **flask-limiter ≥3.5** (rate limiting), **flask-wtf ≥1.3** (CSRF/forms)
- **structlog ≥24.4** — structured logging

## Frontend
- **Jinja2 templates** — single-page `dashboard/templates/dashboard.html` (no SPA framework)
- **App shell pattern** — fixed grouped left-sidebar nav (Operations / Finance / Platform) + slim sticky topbar; off-canvas sidebar on mobile; class-driven active states (`switchTab()`)
- **Tailwind CSS 4.3** — compiled at build time via Node stage (`dashboard/static/tailwind.src.css` → `dashboard/static/tailwind.css`; theme and sources live in the CSS, there is no JS config)
- **Vanilla JS** + CDN libraries:
  - **marked** (Markdown render) · **DOMPurify 3.0.9** (sanitize LLM output) · **lucide** (icons)
- **Design language** — Enterprise Dark: gradient cards (`#121b30→#0f1628`), 14px radii, accent-bar KPIs, ops-console list rows for job/agent status (failures pinned, summary chips)

## Data Layer
- **PostgreSQL 15** — primary datastore
  - Prod: **Cloud SQL** (single instance, 5 logical DBs: `om_db`, `ar_db`, `ap_db`, `office_manager_db`, `finance_db`)
  - Local: **`pgvector/pgvector:pg15`** Docker image — live deploy on host port **15433**
    (`docker-compose.yml`), throwaway test stack on **15434** (`docker-compose.test.yml`)
  - **No SQLite anywhere** — `get_connection()` always returns Postgres
- **psycopg2-binary ≥2.9.9** — driver (via a `CompatibleConnection` that translates `?`→`%s`)
- **Alembic ≥1.13** — migrations (one tree per database under `migrations/<db>/`)
- **pgvector ≥0.3** — vector store extension (RAG, `rag_documents` table)
- **DuckDB ≥0.10** — in-process engine for cross-database analytics / Text-to-SQL ("Analyst mode")

## AI / LLM
- **Google Gemini** via **google-genai ≥1.0** SDK (default provider, no GPU/local server)
  - `gemini-2.5-flash` — helpers, routing, SQL gen · `gemini-2.5-pro` — live agent chat
  - Embeddings: **`text-embedding-004`** (768-dim) via the same SDK
- **LiteLLM ≥1.40** — provider-agnostic backend (swap to OpenAI/Bedrock/etc. via config; default empty = native Gemini)
- **LangChain + LangGraph** (`langgraph ≥0.2`, `langchain-google-genai ≥2.0`) — ReAct agent loop
- **MCP (Model Context Protocol):**
  - **langchain-mcp-adapters ≥0.1**, **fastmcp ≥3.0**
  - Servers: **PowerTrack** (AlsoEnergy live monitoring, OAuth 2.1) + **sipp_db** (local read-only stdio server)

## Cloud & Infrastructure (GCP primary; AWS + Azure at parity since W12/W10)
- **Pulumi (Python)** — IaC; `pulumi ≥3.0`, **pulumi-gcp ≥7.0** (GCP), **pulumi-aws 6.83.4** (AWS), **pulumi-azure-native 3.25.0** (Azure)
- **AWS in use (W12):** ECS Fargate (dashboard service + agent tasks), ALB + target group (`/health`), EventBridge Scheduler (6-field crons), RDS PostgreSQL, Secrets Manager, ECR, CloudWatch Logs
- **Azure in use (W10):** Container Apps (dashboard + scheduled Jobs), ACR, Key Vault, Flexible Server
- **GCP services in use:**
  - **Cloud Run v2** — Service (dashboard) + Jobs (agents, scheduled)
  - **Cloud SQL** (Postgres) + **Cloud SQL Auth Proxy v2**
  - **Secret Manager** — all runtime secrets
  - **Cloud Storage** — file/document storage
  - **Cloud Scheduler** — cron → Cloud Run Jobs
  - **Artifact Registry** — container images
  - **Compute** — Global LB + **IAP** (auth at the load balancer) + Managed SSL
  - **IAM** — service accounts / bindings
- **Deployment CLI:** `deploy.py` (cross-platform, wraps Pulumi)

## Containerization
- **Docker** — multi-stage, multi-target build (`agents`, `dashboard`, `local-scheduler`); a Node stage compiles Tailwind
- **docker-compose** — local full stack on Linux (Postgres + scheduler + dashboard)

## External Integrations
- **Google APIs** — `google-api-python-client ≥2.100`, `google-auth-oauthlib` (Gmail, Drive, Tasks, Calendar)
- **QuickBooks Online** — `intuit-oauth`, `python-quickbooks ≥0.9`
- **Plaid** — `plaid-python ≥8.0` (bank balances / reserves)
- **AlsoEnergy PowerTrack** — via MCP (above)

## Document & Data Processing
- **PDF:** PyPDF2 ≥3.0, pdfplumber ≥0.10, PyMuPDF ≥1.23
- **OCR:** Pillow ≥10.0 + Tesseract (system binary, Docker-installed)
- **Excel/tabular:** openpyxl ≥3.1, pandas ≥2.0
- **Matching/parsing:** rapidfuzz ≥3.0 (fuzzy), beautifulsoup4 ≥4.12 + lxml ≥4.9 (HTML/email)

## ML / Geo
- **scikit-learn ≥1.3** — DBSCAN (haversine geo-clustering for the inverter matrix)
- **geopy ≥2.4**

## Automation
- **Playwright ≥1.40** (Chromium) — bank-portal scraping
- **APScheduler ≥3.10** — local scheduler (prod uses Cloud Scheduler)

## Storage Abstraction
- **google-cloud-storage ≥2.18**, **s3fs ≥2024.2**, **boto3 ≥1.34** — behind a provider factory (`SECRETS_BACKEND` / storage backend selectable)

## Validation / HTTP / Config
- **pydantic ≥2.5**, **requests ≥2.31**, **aiohttp ≥3.9**, **python-dotenv ≥1.2**

## Testing
- **pytest ≥8.0**, **pytest-flask ≥1.3**, **pytest-playwright ≥0.5**
- Integration tests run against **real Docker Postgres** (port **15433**, hardcoded in
  `tests/integration/conftest.py`), not mocks — see `CLINE.md` for the stack setup

## Cross-Cutting Conventions (adopt these for consistency)
- **Config-driven**: per-tenant data in `config/*.json`; identity in `config/tenant.json`; **no business names hardcoded in source**
- **Secrets**: GCP Secret Manager (prod) / `.env.local` or shell env (local); never inline, never committed
- **Auth**: GCP IAP at the load balancer (prod) with a local API-key/password fallback; **DB-backed RBAC** roles
- **SQL**: parameterized only (`?` via `CompatibleConnection`); idempotent DDL (`CREATE TABLE IF NOT EXISTS`, `ON CONFLICT`)
- **Graceful degradation**: external/LLM/RAG failures log + return empty/cached, never crash the request
