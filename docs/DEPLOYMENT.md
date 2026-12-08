# Deployment Reference

---

## Overview

sipp-office-manager supports three deployment modes:

| Mode | Where it runs | When to use |
|---|---|---|
| **Local (Docker Compose)** | Docker Compose on a Linux host | Development, personal use, no cloud budget |
| **GCP (Cloud Run)** | Google Cloud Run + Cloud SQL | Production, multi-user, managed infrastructure |
| **AWS (ECS)** | ECS Fargate + RDS | Production on AWS (full parity since W12) |
| **Azure (Container Apps)** | Container Apps + Flexible Server | Production on Azure (W10) |

---

## Local Deployment — Docker Compose

Three services, all on one host. The same images deploy to Cloud Run — no code
differences between local and cloud.

```
docker compose
  ├── postgres    (127.0.0.1:15433 — named volume, survives rebuilds)
  ├── dashboard   (Flask — http://127.0.0.1:5050)
  └── scheduler   (APScheduler — every agent on its cron)
```

Local runs against the containerized Postgres. To point local agents at Cloud SQL
instead, see Option C in [SETUP.md](SETUP.md).

### Deploy

```bash
cp .env.local.example .env.local     # GEMINI_API_KEY, DB_PASSWORD, ...
docker compose up -d --build
curl http://127.0.0.1:5050/health
```

### Two rules that cause most local confusion

**1. Application code is baked into the images.** `docker compose restart` restarts the
*old* image. Anything under `dashboard/`, `core/`, `db/` or `agents/` needs:

```bash
docker compose up -d --build          # all services
docker compose up -d --build dashboard # just one
```

`modules/`, `config/` and `credentials/` are bind-mounted and take effect immediately —
which is why editing an agent script needs no rebuild but editing a provider does.

**2. `config/` is mounted read-only; `credentials/` is read-write.** Anything the
application rewrites at runtime must live under `credentials/`:

| What | Where | Why |
|---|---|---|
| Rotated Enphase/Tesla refresh tokens | `credentials/monitoring-tokens.json` | Written on every refresh; losing the rotation means a dead token next run |
| AlsoEnergy site-id → name cache | `credentials/ae-sites-cache.json` | Refreshed from the API when older than 7 days |
| Google OAuth tokens | `credentials/token-*.json` | Rewritten on refresh (unused under service-account auth) |

A write failure to those paths is logged as a **warning**, not silently — an unsaved
rotation is a credential that dies on the next run.

### Verifying a deployment

```bash
docker compose ps                                     # all three healthy
curl -s http://127.0.0.1:5050/health
python3 -m pytest tests/unit/ tests/compliance/ -q
```

Then exercise the credential surface, which is the fastest signal that the deployment is
actually wired to its external services:

```bash
curl -sN -X POST http://127.0.0.1:5050/api/execute/infra_check \
     -H 'Content-Type: application/json' -d '{"flags":{}}'
```

Bank checks warn by design (manual MFA). Any other `FAIL` is real.

---

## Cloud Deployment — GCP / AWS / Azure

sipp-office-manager runs on Google Cloud Run (default), AWS (via Pulumi + deploy.py),
or Azure (via Pulumi + deploy.py). All infrastructure is defined as code in `infra/`
and managed through a single cross-platform CLI.

> **Since 2026-08-14 (W5) the GCP leg is this tenant's PRODUCTION.** All
> three legs are live-verified. Cross-cloud mechanics (action parity, job
> derivation, bootstrap shapes, honest-verify doctrine, teardown patterns)
> live in **[docs/MULTI_CLOUD.md](MULTI_CLOUD.md)** — read that first when
> working across legs; this file is the per-leg operational reference.

| Component | GCP | AWS | Azure |
|---|---|---|---|
| Public entry | custom domain → reserved static IP → HTTPS LB → **IAP** → Cloud Run | ALB DNS name (HTTP:80) | Container Apps ingress FQDN (HTTPS) |
| Web dashboard | Cloud Run `sipp-dashboard` (internal-LB ingress, 0–2 inst, 1Gi) | ECS Fargate + ALB `/health` | Container App `sipp-dashboard` |
| Agent runners | 27 Cloud Run Jobs (20 config-derived agents + 7 script jobs) | ECS Fargate tasks (EventBridge `RunTask`) | Container Apps scheduled Jobs |
| Cron triggers | Cloud Scheduler (22, 5-field, per-job timezone) | EventBridge Scheduler (6-field, 1=Sunday, UTC-shifted) | Container Apps triggers (5-field, 0=Sunday, UTC-shifted) |
| Job/schedule source | `infra/gcp/gcp_joblist.py` (from office-config) | `infra/aws/aws_joblist.py` | `infra/azure/joblist.py` |
| Database | Cloud SQL `sipp-db` (Postgres 15, 5 DBs) | RDS PostgreSQL | Flexible Server (Postgres 15) |
| File storage | Google Drive API | S3 (via S3FileStore) | Google Drive API |
| Config backups | GCS `sipp-{project}-data` | S3 bucket | — (config baked into image) |
| Secrets | GCP Secret Manager (30; containers by Pulumi, versions ONLY by `--action secrets`) | AWS Secrets Manager | Azure Key Vault |
| LLM | Gemini API (default) or any LiteLLM provider | Same | Same |
| Docker images | Artifact Registry | ECR | ACR |
| DB bootstrap | operator-side proxy as `DB_DDL_USER=postgres` + dashboard cold-start self-migrate | `sipp-db-bootstrap` ECS task (in-VPC, polled) | `sipp-db-bootstrap` Container Apps Job (polled) |

---

## deploy.py — The Deployment CLI

`deploy.py` at the project root is the single cross-platform entry point for all deployment
operations. It reads Pulumi stack outputs and calls `gcloud`, `docker`, and `pulumi` CLI tools.

```bash
# New customer — full deployment in one command
python deploy.py --stack <customer> --cloud gcp --action all

# Individual actions
python deploy.py --stack <customer> --cloud gcp --action up        # pulumi up
python deploy.py --stack <customer> --cloud gcp --action build     # docker build + push
python deploy.py --stack <customer> --cloud gcp --action secrets   # upload credential files
python deploy.py --stack <customer> --cloud gcp --action verify    # health checks
python deploy.py --stack <customer> --cloud gcp --action status    # show service state
python deploy.py --stack <customer> --cloud gcp --action halt      # scale dashboard to 0
python deploy.py --stack <customer> --cloud gcp --action resume    # restore dashboard
python deploy.py --stack <customer> --cloud gcp --action reauth    # explicit GCP credential refresh
python deploy.py --stack <customer> --cloud gcp --action migrate   # run Alembic migrations
python deploy.py --stack <customer> --cloud gcp --action grants    # re-apply DB grants
python deploy.py --stack <customer> --cloud gcp --action refresh   # refresh stack outputs
python deploy.py --stack <customer> --cloud gcp --action undeploy  # remove services, keep data
python deploy.py --stack <customer> --cloud gcp --action destroy   # tear down everything

# AWS deployment (W12: full parity — same actions as GCP)
python deploy.py --stack <customer> --cloud aws --action all
python deploy.py --stack <customer> --cloud aws --action up
python deploy.py --stack <customer> --cloud aws --action secrets
python deploy.py --stack <customer> --cloud aws --action migrate   # sipp-db-bootstrap ECS task (in-VPC)
python deploy.py --stack <customer> --cloud aws --action verify    # /health 200 + schedules
```
### `scripts/cloud-deploy.sh` — robust, resumable local deploy wrapper (GCP)

`deploy.py --action all` is the low-level primitive but is all-or-nothing and has no answer for the
failure modes that occur in practice (stale gcloud user token + healthy ADC, `pulumi up` 409s on
out-of-band secrets, DB grants/migrations skipped when the proxy isn't up, infra-wiring bugs that
fail after a 6-minute build). `scripts/cloud-deploy.sh` orchestrates `deploy.py`'s individual
actions and recovers from each of those automatically:

```bash
bash scripts/cloud-deploy.sh                  # full run; resumes from saved state
bash scripts/cloud-deploy.sh --from-start     # ignore state, run everything
bash scripts/cloud-deploy.sh --only up verify # run just these phases
bash scripts/cloud-deploy.sh --skip smoke     # full run minus the infra-check smoke phase
bash scripts/cloud-deploy.sh --stack acme      # default: config/local/tenant.json
bash scripts/cloud-deploy.sh --dry-run        # print the plan without executing
```

Phases (in order): `preflight proxy build secrets up grants migrate verify smoke`.

- **preflight** — tool checks, ADC → `CLOUDSDK_AUTH_ACCESS_TOKEN` delegation (same contract as
  deploy.py's internal refresh), an early `pulumi preview` that surfaces infra-wiring bugs in ~5s,
  and git provenance (dirty-tree / non-main warnings).
- **up** — detects `Error 409: Secret [...] already exists` (the out-of-band secret created by
  `--action secrets`), `pulumi import`s each such secret into state, and retries. This is the only
  automatic retry; every other failure stops with the phase named for a clean resume from `logs/cloud-deploy.state`.
- **migrate / grants** — ensures the Cloud SQL proxy is up and `DB_PASSWORD`/`DB_DDL_PASSWORD` are
  exported from `.env.local` / Secret Manager so the DB phases actually run (deploy.py silently
  skips them otherwise).
- **smoke** *(on by default; `--skip=smoke`)* — executes the real `sipp-infra-check` Cloud Run job
  with the freshly-deployed image, waits for completion, and verifies the `eia_api` health check
  passed in the live DB. It also **fails the deploy** when the executed job's own log carries a
  critical auth/token marker (`invalid_grant`, `Auth token error`, `refresh token expired/revoked`)
  — a YELLOW-by-design exit 0 must not hide a broken credential (run #1362: the QBO token was
  clobbered by the secrets phase and smoke still ACCEPTED because only `eia_api` was checked).

State is recorded per completed phase in `logs/cloud-deploy.state` (gitignored); a failure exits
naming the phase and the wrapper rerun resumes from there. **State exists only to resume a failed
run** — on an all-successful completion it is cleared automatically, so the next deploy starts fresh
(no need for `--from-start` unless you deliberately want to ignore a failed run's state). GCP-only —
AWS/Azure remain `deploy.py`'s domain.

### GCP Credential Refresh (automated)

`deploy.py` auto-detects and refreshes stale GCP credentials before any GCP action.
There are two separate credential stores that expire independently:

| Store | File | Refreshed by |
|---|---|---|
| User token | `~/.config/gcloud-sipp/credentials.db` | `gcloud auth login --no-launch-browser` |
| ADC token | `~/.config/gcloud-sipp/application_default_credentials.json` | `gcloud auth application-default login --no-launch-browser` |

**You do not need to run gcloud auth commands manually.** When credentials are stale,
any `deploy.py` action prompts through the refresh automatically using the
`--no-launch-browser` copy/paste flow: it prints a URL, you open it in any browser
(the Windows one, on WSL2), and paste the verification code back into the terminal.
The browser-launching flow is deliberately never used — it hangs on WSL2, and a
backgrounded deploy with no terminal now fails loudly with instructions instead of
waiting forever on an invisible prompt.

To refresh explicitly before a deploy session:

```bash
python3 deploy.py --stack your-tenant --cloud gcp --action reauth
```

**Debugging auth failures:** if still failing after `reauth`, delete the ADC file and retry:

```bash
rm ~/.config/gcloud-sipp/application_default_credentials.json
python3 deploy.py --stack your-tenant --cloud gcp --action reauth
```

### Action reference

| Action | What it does |
|---|---|
| `up` | Runs `pulumi up` — provisions/updates all infrastructure. On first run, pass `skipCloudRun` config to skip Cloud Run until images exist. **Before provisioning Cloud Run it pins the current `dashboard`/`jobs` image digests** (`sipp:{dashboard,jobs}ImageDigest`) so a code-only rebuild produces a real pulumi diff and rolls a new revision — without this, the mutable `:latest` tag would make `pulumi up` report "unchanged" and silently keep serving the old image. |
| `build` | Builds `dashboard:latest` and `jobs:latest` Docker images; pushes to Artifact Registry (GCP), ECR (AWS, two repos), or ACR (Azure). Config sync is GCP-only (S3/Blob uploads were write-only — deleted in W10/W12). |
| `secrets` | Reads local credential files from `credentials/` and uploads to Secret Manager / AWS Secrets Manager. Prints manual instructions for API keys (Gemini, dashboard keys). |
| `verify` | Queries Cloud SQL state, checks Cloud Run service URL, verifies every config-derived Cloud Run job exists (20 agent jobs + 7 script jobs, from `gcp_joblist.cloud_jobs()` ∪ `SCRIPT_JOBS`), and runs the **DB access check** (`sipp_app` can read every table). |
| `grants` | Ensures + verifies `sipp_app` has access to every table in all 5 databases (idempotent). Run after a backup/restore. Also re-asserted automatically by `up`/`all`. |
| `migrate` | Runs `scripts/db_migrate.py upgrade head` across all 5 databases (Alembic). **Runs automatically inside `up` and `all`**, and the dashboard container also runs it on every cold start — so new tables/columns propagate without a manual step. Run standalone to force-apply: `--action migrate`. |
| `status` | Prints stack info and monthly cost estimate without making any changes. |
| `halt` | Scales `sipp-dashboard` to 0 instances to minimize costs. Cloud SQL keeps running. |
| `resume` | Restores `sipp-dashboard` to min=0/max=2. |
| `all` | Full new deployment: `up --skipCloudRun` → `build` → `up` (which runs `migrate`) → `secrets` → `grants` → `migrate` → `verify`. |
| `reauth` | Refresh both GCP credential stores (user token + ADC) without running any other action. Run this at the start of a deploy session if you know credentials are stale. |

> **DB privileges & restores.** Tables are owned by the `postgres` admin while the app
> connects as `sipp_app`, so `sipp_app` needs explicit grants or every read fails with
> `permission denied`. A logical restore (`scripts/db-restore.py`, which DROP+CREATEs each
> DB) resets ownership/privileges. Grants are therefore re-applied automatically by `up`,
> `all`, and at the end of a restore — and can be run any time with
> `python deploy.py --stack <c> --cloud gcp --action grants` or
> `python scripts/grant_db_access.py`. Requires Secret Manager `db-postgres-password`
> (the admin password) or `$DB_ADMIN_PASSWORD`.

### Database migrations (schema changes)

Schema lives in Alembic migrations under `migrations/<db>/versions/`. **You never apply
them by hand in the cloud** — they run automatically on every deploy:

- `deploy.py --action up` (and therefore `--action all`) runs `migrate` against all 5 DBs.
- The **dashboard Cloud Run container runs `db_migrate.py upgrade head` on every cold
  start** (`scripts/cloud-entrypoint.sh`), so a new revision lands as soon as the new
  image rolls — even if the deploy-time migrate step hit a transient proxy error.

So the **normal update workflow already migrates**: a code change that adds a migration
needs nothing extra — `build` → `up` applies it. To force it independently:

```bash
python deploy.py --stack <customer> --cloud gcp --action migrate
```

> Migrations run as the **`postgres` admin** in the cloud, so owner-only DDL (CREATE
> TABLE/INDEX) succeeds. They are followed by `grants` so `sipp_app` can read the new
> tables. (Locally, the docker DB is built from `schema_postgres.sql` and Alembic replay
> as `sipp_app` will fail on owner-only steps — that's expected and local-only.)

### First deployment workflow

```bash
# 1. Install Pulumi
curl -fsSL https://get.pulumi.com | sh

# 2. Install Pulumi GCP provider
cd infra/gcp && pip install -r requirements.txt && cd ../..

# 3. Initialize stack for this customer
cd infra/gcp
pulumi stack init <customer>
cp Pulumi.<your-tenant>.yaml Pulumi.<customer>.yaml
# Edit Pulumi.<customer>.yaml — set projectId, region, tenantId, adminEmail
pulumi config set --secret sipp:dbPassword "$(python -c 'import secrets; print(secrets.token_hex(16))')" --stack <customer>
cd ../..

# 4. Full deployment (provisions infra, builds images, uploads secrets, verifies)
python deploy.py --stack <customer> --cloud gcp --action all
```

### Update workflow (code change)

```bash
python deploy.py --stack <customer> --cloud gcp --action build   # rebuild images
python deploy.py --stack <customer> --cloud gcp --action up      # update Cloud Run
python deploy.py --stack <customer> --cloud gcp --action verify  # confirm health
```

### Rotate a secret

```bash
# Upload a new credential file
python deploy.py --stack <customer> --cloud gcp --action secrets

# Or upload a single secret manually
echo "<new-key>" | gcloud secrets versions add gemini-api-key --data-file=- --project=<project-id>
```

---

## Pulumi Stacks

Each customer is a separate Pulumi stack. Stack config files live in `infra/gcp/`:

```
infra/gcp/
  Pulumi.yaml          ← project definition + config schema
  Pulumi.<your-tenant>.yaml      ← Your Company production stack (do not edit)
  Pulumi.acme.yaml     ← example new GCP customer
infra/aws/
  Pulumi.yaml
  Pulumi.acme.yaml     ← example new AWS customer
```

**GCP stack config keys** (`Pulumi.<customer>.yaml`):

```yaml
config:
  gcp:project: <gcp-project-id>
  sipp:projectId: <gcp-project-id>
  sipp:region: us-central1
  sipp:tenantId: <short-slug>
  sipp:gdriveFolderName: "<Google Drive base folder name>"
  sipp:adminEmail: admin@customerdomain.com
  sipp:skipCloudRun: "false"
  # sipp:dbPassword — set with: pulumi config set --secret sipp:dbPassword <password>
```

---

## GCP Resources Provisioned

All resources are created by `infra/gcp/__main__.py` via `pulumi up`:

| Resource | Name | Sizing |
|---|---|---|
| Artifact Registry | `sipp` (DOCKER) | must be emptied by hand before `pulumi destroy` |
| Service Account | `sipp-runner@{project}.iam.gserviceaccount.com` | 5 project roles + IAP accessor + impersonation target for the verify probe |
| **Static IP** | `sipp-dashboard-ip` (global) | **THE DNS ANCHOR** — top-level, `protect=True`, adopted via `pulumi import` on rebuilds, never recreated (`infra/gcp/__main__.py` ~:78) |
| GCS Bucket | `sipp-{project}-data` | Standard, `force_destroy=False` |
| Cloud SQL | `sipp-db` (Postgres 15) | `db-f1-micro`, auto-grow, `deletion_protection` from `sipp:dbDeletionProtection` (default true) |
| 5 Databases | `om_db`, `ar_db`, `ap_db`, `office_manager_db`, `finance_db` | pgvector created manually per DB before any restore |
| 30 Secrets | containers only — **no placeholder versions** (they destroyed real DB passwords once; see DECISIONS 2026-06-12) | real versions via `--action secrets`; version-less secrets get a blank backstop version |
| Cloud Run Service | `sipp-dashboard` | 0–2 instances, **1Gi**/1CPU (512Mi OOMed /api/chat), internal-LB ingress, `DB_DDL_USER` injected for cold-start migrate |
| 27 Cloud Run Jobs | 20 agents (from `gcp_joblist.cloud_jobs`) + 7 script jobs | 512Mi–1Gi per `_JOB_RESOURCES` |
| 24 Cloud Scheduler | derived from office-config schedules + script-job crons | America/Los_Angeles, `paused=sipp:jobsPaused` |
| HTTPS LB + IAP | NEG → backend (IAP on) → managed cert → URL map → proxy → fwd-rule on the static IP | IAP members: admin user + runner SA; **IAP service agent holds run.invoker on the service** |
| Log metric + alert | `sipp/error_log_count` + alert policy | notification channels: none by default |

**Stack config keys** (`Pulumi.<stack>.yaml`, gitignored — copy
`Pulumi.example.yaml`; **back up the file and the passphrase in a vault**,
losing them once cost a full config reconstruction):
`gcp:project`, `sipp:projectId`, `region`, `adminEmail`, `dashboardDomain`,
`dbPassword` (secret), `jobsPaused`, `dbDeletionProtection`,
`iapProgrammaticClientId` (the JWT audience for programmatic IAP access —
the runner SA's uniqueId works), `gdriveFolderName`, plus deploy.py-managed
`skipCloudRun` / `dashboardImageDigest` / `jobsImageDigest`.

**Secrets provisioned (30):** 13 credential files + 8 env-sourced
integration secrets + the value-only set (`db-password` — defaults from
`sipp:dbPassword`, `db-postgres-password`, `db-readonly-password`,
`gemini-api-key`, `dashboard-secret-key`, `dashboard-api-key`,
`sunwest-master-pwd`, `plaid-config`) — ALL uploaded by
`deploy.py --action secrets`; nothing is "manual command printed" any more.
Under service-account Gmail (`gmail_auth: "service_account"`) the `token-*`
files legitimately do not exist; those secrets carry the blank backstop
version and the delegation path never reads them.

---

## Google Auth in Cloud Deployments

Which secrets matter depends on `gmail_auth` in tenant config.

**Service-account mode (`gmail_auth: "service_account"`)** — the Gmail and Drive paths
read no `token-*` secrets at all. What matters instead:

- The service-account **key file** must be mounted and pointed at by
  `GOOGLE_APPLICATION_CREDENTIALS` (or `GMAIL_SA_KEY_FILE`). A key *file* is required:
  only `service_account.Credentials` supports `with_subject`, so an attached Cloud Run
  identity cannot impersonate a mailbox without going through the IAM Credentials API.
- A Workspace super-admin must have authorized that key's numeric client ID for the Gmail
  and Drive scopes. Verify with `python3 setup/check-gmail-delegation.py`.

**OAuth mode (default)** — `token-om`, `token-ar`, `token-ap`, `token-invoicing`,
`token-cash` and `gdrive-token` must be present in Secret Manager and refreshed before
they expire. `deploy.py --action secrets` uploads whatever exists locally and prints
`SKIP <name>` for anything missing, so a partial upload is not an error.

Either way the agents themselves are unchanged: every Gmail consumer funnels through
`core/providers/email/gmail.py::_build_service`, and Drive through
`core/providers/storage/gdrive.py`. Switching modes is a config change plus a redeploy.

## Environment Variables (Cloud Run)

Injected into Cloud Run containers at deploy time via `pulumi up`.

| Variable | Source | Description |
|---|---|---|
| `PROJECT_ID` | Pulumi config | GCP project ID |
| `DB_HOST` | Derived from Cloud SQL connection name | Unix socket `/cloudsql/{conn}` |
| `DB_PORT` | Hardcoded `5432` | PostgreSQL port |
| `DB_USER` | Hardcoded `sipp_app` | Database user |
| `DB_PASSWORD` | Secret Manager `db-password` | Never set as plain env var |
| `GEMINI_API_KEY` | Secret Manager `gemini-api-key` | LLM API key |
| `GCS_BUCKET` | Derived from project ID | Config backup bucket |
| `CLOUD_RUN` | Set by `cloud-entrypoint.sh` | Signals cloud runtime mode |
| `SECRETS_BACKEND` | Optional | `env` or `aws` for non-GCP deployments |
| `S3_BUCKET` | Optional | Enables `S3FileStore` instead of GCS |

---

## Cloud Scheduler Cron Triggers

| Job | Schedule | Target | Notes |
|---|---|---|---|
| `sipp-om-daily` | `0 7 * * *` | `sipp-om-manager` | Daily O&M run |
| `sipp-om-threads` | `0 14 * * *` | `sipp-om-manager` | `AGENT_MODULE=om_threads` |
| `sipp-om-weekly` | `0 8 * * 1` | `sipp-om-manager` | `AGENT_MODULE=om_weekly` |
| `sipp-ar-checker` | `0 8 * * 2` | `sipp-ar-checker` | Tuesday 8 AM |
| `sipp-ap-checker` | `0 8 * * 1` | `sipp-ap-checker` | Monday 8 AM |
| `sipp-cash-mgmt` | `0 9 25 * *` | `sipp-cash-mgmt` | 25th of month |
| `sipp-ppa-invoicing` | `0 9 2 * *` | `sipp-ppa-invoicing` | 2nd of month |
| `sipp-entity-calendar` | `0 6 * * *` | `sipp-entity-calendar` | Daily 6 AM |
| `sipp-infra-check` | `30 6 * * *` | `sipp-infra-check` | Daily 6:30 AM |
| `sipp-rag-index` | `0 3 * * *` | `sipp-rag-index` | Nightly 3 AM |

All schedules run in `America/Los_Angeles` timezone.


---

## Cloud SQL Maintenance

```bash
# Start proxy for local development
python scripts/cloud-sql-proxy.py start

# Run a query
python scripts/cloud-sql-proxy.py query "SELECT COUNT(*) FROM runs" --db office_manager_db

# Run DDL
python scripts/cloud-sql-proxy.py alter "TRUNCATE routing_log" --db office_manager_db

# Stop/restart Cloud SQL to save costs
gcloud sql instances patch sipp-db --activation-policy=NEVER --project=<project>
gcloud sql instances patch sipp-db --activation-policy=ALWAYS --project=<project>
```

> **`db-password` gotcha.** The secret value ends in a carriage return (`\r`) that is
> part of the password. `cloud-sql-proxy.py` reads it as raw bytes and strips only the
> trailing `\n`. If you fetch it manually, do **not** strip the `\r` (e.g. avoid plain
> `$(... | tr -d '\r')` or `.strip()`), or auth will fail with
> `password authentication failed for user "sipp_app"`. The bundled proxy binary is v2.

---

## Authentication (Identity-Aware Proxy)

The dashboard is protected by GCP IAP. Configure after deploying via Pulumi:

```bash
# Enable IAP on the backend service (one-time)
gcloud iap web enable --resource-type=backend-services --service=sipp-dashboard-backend

# Add a user
gcloud iap web add-iam-policy-binding \
  --resource-type=backend-services --service=sipp-dashboard-backend \
  --member=user:someone@domain.com --role=roles/iap.httpsResourceAccessor

# Add entire domain
gcloud iap web add-iam-policy-binding \
  --resource-type=backend-services --service=sipp-dashboard-backend \
  --member=domain:customerdomain.com --role=roles/iap.httpsResourceAccessor
```

---

## Cost Estimate (GCP, default config)

| Resource | Est. Monthly |
|---|---|
| Cloud SQL `db-f1-micro` | ~$7 |
| HTTPS Load Balancer (for IAP) | ~$18 |
| Cloud Run dashboard (scale-to-zero) | ~$0 |
| Cloud Run Jobs (27: 20 agents + 7 script jobs) | ~$1 |
| Cloud Scheduler (24 jobs) | ~$0.40 |
| Gemini API (~100 calls/day) | ~$0–3 |
| **Total** | **~$27–30/month** |

> The job and scheduler counts above are derived from `config/office-config.json`
> (see the topology table earlier in this file). The dollar figures are
> first-order estimates and have not been re-priced since the counts changed —
> treat them as indicative, not as a quote.

---

## Importing existing resources under Pulumi

`deploy.py` + Pulumi is the only deployment path. To bring pre-existing GCP resources
(e.g. an older Your Company deployment) under Pulumi management:

```bash
cd infra/gcp
pulumi import gcp:sql/databaseInstance:DatabaseInstance sipp-db sipp-db --stack your-tenant
pulumi import gcp:storage/bucket:Bucket sipp-data sipp-your-gcp-project-id-data --stack your-tenant
# etc.
```
