# Environment Variables — SIPP Office Manager

This is the canonical reference for every environment variable used by this project,
organized by **where it lives**. Read this before touching deployment scripts or
adding new secrets.

---

## Section A — Deploy/tooling env vars (shell or `.env.local`)

These are needed by the deployment and local-tooling scripts (`deploy.py`,
`scripts/cloud-sql-proxy.py`, `scripts/gcp-setup.py`). Set them in your shell profile
(e.g. `~/.bashrc`), export them in the current session, or put them in `.env.local`
(see Section B). There is no Windows / `setx` tier — the runtime is Linux only.

| Variable | Purpose |
|---|---|
| `PULUMI_CONFIG_PASSPHRASE` | Decrypt Pulumi stack secrets (`Pulumi.<your-tenant>.yaml`) |
| `GEMINI_API_KEY` | Google Gemini LLM API key (local dev, deploy smoke-test) |
| `DASHBOARD_API_KEY` | Dashboard API key for local testing |
| `AE_PASSWORD` | AlsoEnergy portal password (`infra_check`, `cash_management` agents) |
| `TWILIO_AUTH_TOKEN` | (optional) Twilio SMS alerts |
| `COMPOSIO_API_KEY` | (optional) Composio integration |

### Setup for a new machine

Export the values in your shell (or add them to `.env.local`):

```bash
export PULUMI_CONFIG_PASSPHRASE="<value from 1Password / team vault>"
export GEMINI_API_KEY="<value from aistudio.google.com>"
export DASHBOARD_API_KEY="<value — e.g. sipp-local-2026>"
export AE_PASSWORD="<value from AlsoEnergy account>"
```

### Secret rotation

After rotating any value:
1. Update the value in your shell profile / `.env.local`
2. Re-open the shell (or `source` it) so the new value is loaded
3. Re-run any tool that needed the old value
4. For `PULUMI_CONFIG_PASSPHRASE`: also update the Pulumi stack file comment in
   `infra/gcp/Pulumi.<your-tenant>.yaml`

---

## Section B — `.env.local` (local dev only, git-ignored)

Local development config. Copy `.env.example` to `.env.local` and fill in values.
Never commit `.env.local`.

| Variable | Purpose |
|---|---|
| `DB_HOST` | Local Postgres host (default: `127.0.0.1`) |
| `DB_PORT` | Local Postgres port (`5432` for Cloud SQL proxy / in-container, `15433` for the local Docker deploy, `15434` for the test stack) |
| `DB_USER` | App DB user (`sipp_app`) |
| `DB_PASSWORD` | App DB password |
| `DB_READONLY_USER` | Read-only DB user |
| `DB_READONLY_PASSWORD` | Read-only DB password |
| `POSTGRES_ROOT_PASSWORD` | Postgres superuser password (local Docker only) |
| `DASHBOARD_REQUIRE_AUTH` | `true`/`false` — enable dashboard login locally |
| `DASHBOARD_SECRET_KEY` | Flask session secret (any random string for local dev) |
| `PORT` | Dashboard port override (default: `5050`) |
| `GOOGLE_OAUTH_CLIENT_ID` | OAuth 2.0 client ID for dashboard Google login |
| `GOOGLE_OAUTH_CLIENT_SECRET` | OAuth 2.0 client secret |
| `SUNWEST_MASTER_PWD` | Sunwest Bank portal master password |
| `PT_TOKEN` | AlsoEnergy PowerTrack API token (for direct API calls) |
| `LOG_LEVEL` | Python log level override (`DEBUG`, `INFO`, etc.) |
| `RATELIMIT_STORAGE_URI` | Redis URI for Flask-Limiter (default: in-memory) |

---

### Google auth mode (added 2026-07-31)

Gmail and Drive can run on OAuth user tokens (default) or on a service account
using Workspace domain-wide delegation. Full setup: `docs/gmail-service-account.md`.

| Variable | Purpose |
|---|---|
| `GMAIL_AUTH` | `service_account` or `oauth` — overrides tenant `gmail_auth`, per process |
| `DRIVE_AUTH` | Pins Drive independently; defaults to whatever `GMAIL_AUTH` resolves to |
| `GMAIL_DELEGATED_USER` | Default mailbox to impersonate |
| `GMAIL_SA_KEY_FILE` | Service-account key path, checked before `GOOGLE_APPLICATION_CREDENTIALS` |
| `MONITORING_TOKEN_STORE` | Where rotated Enphase/Tesla tokens persist (default `credentials/monitoring-tokens.json`) |
| `AE_SITES_CACHE` | Cached AlsoEnergy site-id → name map (default `credentials/ae-sites-cache.json`) |

> `config/` is mounted **read-only** in Docker, so anything the app must rewrite at
> runtime — rotated OAuth tokens, the AE site cache — lives under `credentials/`,
> which is bind-mounted read-write. A write failure there is logged loudly because
> an unsaved rotation means the next run replays a dead token.

When `gmail_auth=service_account`, the `token-*` secrets below are no longer read
by the Gmail path; the service-account key is what matters.

## Section C — GCP Secret Manager (Cloud Run, auto-loaded by `cloud-entrypoint.sh`)

These are uploaded once via `deploy.py --action secrets` and mounted as env vars
in Cloud Run. The entrypoint script reads them from Secret Manager using ADC.

| Secret Name | Env Var Set In Container | Purpose |
|---|---|---|
| `db-password` | `DB_PASSWORD` | Cloud SQL app user password |
| `db-postgres-password` | `DB_POSTGRES_PASSWORD` | Cloud SQL superuser (grants, migrations) |
| `db-readonly-password` | `DB_READONLY_PASSWORD` | Read-only user password |
| `gemini-api-key` | `GEMINI_API_KEY` | Gemini LLM API key |
| `google-credentials` | `GOOGLE_CREDENTIALS_JSON` | Service account JSON (Drive, Gmail, etc.) |
| `dashboard-secret-key` | `DASHBOARD_SECRET_KEY` | Flask session secret |
| `dashboard-api-key` | `DASHBOARD_API_KEY` | Dashboard API authentication key |
| `token-om` | `GCLOUD_TOKEN_OM` | OAuth token for O&M Manager agent |
| `token-ar` | `GCLOUD_TOKEN_AR` | OAuth token for AR Checker agent |
| `token-ap` | `GCLOUD_TOKEN_AP` | OAuth token for AP Checker agent |
| `token-invoicing` | `GCLOUD_TOKEN_INVOICING` | OAuth token for PPA Invoicing agent |
| `token-cash` | `GCLOUD_TOKEN_CASH` | OAuth token for Cash Management agent |
| `qbo-creds` | `QBO_CREDENTIALS` | QuickBooks Online OAuth credentials |
| `plaid-tokens` | `PLAID_TOKENS` | Plaid bank connection tokens |
| `plaid-config` | `PLAID_CONFIG` | Plaid client ID + secret |
| `sunwest-creds` | `SUNWEST_CREDENTIALS` | Sunwest Bank portal credentials |
| `sunwest-master-pwd` | `SUNWEST_MASTER_PWD` | Sunwest master password |
| `ae-credentials` | `AE_CREDENTIALS` | AlsoEnergy portal credentials |
| `incorp-credentials` | `INCORP_CREDENTIALS` | Incorp.com filing credentials |
| `mcp-powertrack-tokens` | `MCP_POWERTRACK_TOKENS` | AlsoEnergy MCP OAuth tokens |

Upload or refresh secrets:
```bash
python3 deploy.py --stack your-tenant --cloud gcp --action secrets
```

---

## Section C.5 — AWS Secrets Manager (ECS Fargate, injected by task definitions)

On AWS the task definitions inject `SECRET_*` env vars directly from Secrets
Manager (ECS `secrets:` `valueFrom`), so `cloud-entrypoint.sh` materialises the
credential files exactly as on GCP. `deploy.py --cloud aws --action secrets`
uploads the same `_SECRET_FILE_MAP` + value secrets (one name set across all
three clouds). `CLOUD_PLATFORM=aws` is set by the task definitions and gates
runtime cloud-awareness (DB bootstrap ownership, secret provider auto-select,
MCP OAuth write-back).

| Variable | Set by | Purpose |
|---|---|---|
| `CLOUD_PLATFORM` | Task definitions | `aws` — the single runtime cloud flag |
| `DB_HOST` / `DB_PORT` | Task definitions | RDS endpoint (FQDN → `DB_SSLMODE=require` auto-picked) |
| `DB_USER` / `DB_PASSWORD` | Task definitions / secret | `sipp_app` application role |
| `S3_BUCKET` | Task definitions | S3 bucket for file storage (s3fs backend) |

---

## Section D — Platform-injected (Cloud Run / Cloud Jobs, never set manually)
---

## Section D — Platform-injected (Cloud Run / Cloud Jobs, never set manually)

These are injected by the GCP runtime. Never set them in Secret Manager or `.env.local`.

| Variable | Set by | Purpose |
|---|---|---|
| `K_SERVICE` | Cloud Run | Running service name |
| `K_REVISION` | Cloud Run | Running revision name |
| `K_JOB` | Cloud Jobs | Running job name |
| `PORT` | Cloud Run | Port the container must listen on (overrides `.env.local`) |
| `GOOGLE_CLOUD_PROJECT` | Cloud Run | GCP project ID |
