# Setup Guide

Getting a working deployment from a clean clone. For what each config field means see
[CONFIGURATION.md](CONFIGURATION.md); for cloud rollout see [DEPLOYMENT.md](DEPLOYMENT.md).

> **Read this first.** Real tenant data lives in `config/local/` (gitignored). The
> tracked `config/*.json` files hold only `CHANGE_ME` placeholders. Editing the tracked
> copy appears to work and then silently feeds placeholder data to every agent.

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Python 3.11+ | 3.14 works; the containers run 3.11 |
| Docker + Docker Compose | Recommended path for local |
| An LLM API key | Gemini by default — free at [aistudio.google.com](https://aistudio.google.com) |
| Google Workspace (optional) | Only for the service-account auth path |
| `gcloud` CLI (optional) | Only for Cloud SQL or cloud deployment |

---

## 1. Clone and configure

```bash
git clone <repo-url> sipp-office-manager
cd sipp-office-manager

mkdir -p config/local
cp config/tenant.json config/company-profile.json config/entities.json \
   config/sites.json config/vendors.json config/local/
```

Now edit the copies **in `config/local/`**. The minimum to boot:

| File | Fields that matter immediately |
|---|---|
| `tenant.json` | `tenant_id`, `company_name`, `oauth_allowed_domain`, `gdrive_base_folder` |
| `company-profile.json` | `company_name`, `admin_email`, `gmail.from_email` |
| `entities.json` | one entry per LLC/SPV: `id`, `legal_name`, `ppa_rate_per_kwh`, `system_kw_dc` |
| `sites.json` | one per physical site; `monitoring_system_name` must match the monitoring platform exactly |
| `vendors.json` | O&M vendors; `specialty` drives work routing (see below) |

`vendor_contacts.specialty` is not cosmetic — it routes dispatch. Use the values the
code expects: `O&M/Service`, `Vegetation/Pest Control`, `Panel Washing`,
`Electrical/Equipment`, `Monitoring/Software`.

## 2. Set your LLM key

```bash
export GEMINI_API_KEY="<your key>"
```

Any LiteLLM provider works instead — set `llm_provider` / `llm_model` in
`config/local/llm.json`. Nothing in the codebase is Gemini-specific: all calls go through
`core/gemini_helper.py` → `core/llm_client.py`, which selects `_GeminiBackend` or
`_LiteLLMBackend` from config. The `call_gemini_*` function names are historical.

```json
{ "llm_provider": "openai", "llm_model": "openai/gpt-4o" }
```

---

## Option A — Docker Compose (recommended)

```bash
cp .env.local.example .env.local     # fill in GEMINI_API_KEY, DB_PASSWORD
docker compose up -d --build
curl http://127.0.0.1:5050/health
```

Three services come up: `postgres` (published on **15433**), `dashboard` (5050) and
`scheduler`.

**Two things that will cost you time if you don't know them:**

- **Application code is baked into the images.** `docker compose restart` runs the *old*
  code. After editing anything under `dashboard/`, `core/` or `db/`, use
  `docker compose up -d --build`. Files under `modules/`, `config/` and `credentials/`
  are bind-mounted and take effect immediately.
- **`config/` is mounted read-only.** Anything the app rewrites at runtime — rotated OAuth
  tokens, the monitoring site cache — must live under `credentials/`, which is mounted
  read-write. See `MONITORING_TOKEN_STORE` and `AE_SITES_CACHE` in
  [environment-variables.md](environment-variables.md).

## Option B — Native Python

```bash
pip install -r requirements.txt
python dashboard/app.py        # dashboard on :5050
python scheduler.py            # agent schedules
```

You still need a PostgreSQL instance; `db/connection.py` never falls back to SQLite.

## Option C — Local agents against Cloud SQL

```bash
python scripts/cloud-sql-proxy.py start
python -c "from db.connection import get_connection; c=get_connection('om'); print('connected'); c.close()"
```

Prefer the helper over exporting `DB_PASSWORD` by hand: the stored secret has historically
ended in a carriage return that is *part of* the password, and the helper strips only the
trailing newline.

---

## 3. Initialize the databases

`db/schema_postgres.sql` is the source of truth. Per-module helpers exist for the three
oldest agents:

```bash
python modules/om-manager/scripts/db_init.py
python modules/ar-checker/scripts/db_init.py
python modules/ap-checker/scripts/db_init.py
```

Schema changes go into `db/schema_postgres.sql` **and** an Alembic migration under
`migrations/<db>/versions/`. Run `python scripts/split_schema.py` to regenerate the
per-database files.

> DDL needs the table owner. The app role (`sipp_app`) can read and write rows but cannot
> `CREATE INDEX` or `ALTER TABLE` — those fail with `must be owner of table`. Worse, a
> failed DDL statement aborts the surrounding transaction, so data changes bundled with it
> roll back silently. Run DDL as `psql -U postgres`.

---

## 4. Google authentication

Two supported modes. Pick one — they are mutually exclusive per deployment.

### Mode 1 — Service account (recommended for unattended agents)

No refresh tokens exist, so nothing expires on a timer and nothing is revoked when
someone changes their password. Requires Google Workspace and a super-admin.

```bash
python3 setup/check-gmail-delegation.py --admin   # prints the client ID + scopes
# admin authorizes it in the Admin console
# then in config/local/tenant.json:
#   "gmail_auth": "service_account",
#   "gmail_delegated_user": "ops@yourdomain.com"
python3 setup/check-gmail-delegation.py           # verify — every line should read [OK]
```

Full walkthrough: [gmail-service-account.md](gmail-service-account.md). Drive follows the
same setting via `drive_auth`, which defaults to whatever `gmail_auth` is.

### Mode 2 — OAuth user tokens (default)

```bash
python3 setup/refresh-gmail-token.py --purpose om    # also: ap, ar, cash, invoicing, file-renamer
python3 setup/refresh-gmail-token.py --check-all
python3 setup/auth-gdrive.py                         # Drive token
```

Requires an OAuth client at `credentials/credentials.json` (Desktop app type). The flow is
WSL2-aware: it prints a URL to paste into a Windows browser rather than relying on a
localhost callback, and it refuses to prompt when there is no TTY instead of hanging.

> **If your consent screen is in "Testing", Google revokes refresh tokens after 7 days.**
> Publish the app or set User type to Internal, or you will re-mint every token weekly.

### Other credentials

| Service | Command |
|---|---|
| QuickBooks Online | `python3 modules/ar-checker/scripts/setup-qbo-auth.py` |
| Tesla Fleet (storage) | `python3 scripts/tesla_setup.py` |
| Enphase (storage) | `python3 scripts/enphase_oauth_setup.py` |
| Plaid | `python3 modules/cash-management/scripts/0-plaid-setup.py` |

Enphase and Tesla rotate their refresh token on every use. The rotated value is persisted
by `core/providers/monitoring/local_overlay.py`, which reads **store → seed → env** — so
the `*_REFRESH_TOKEN` env vars are one-time seeds and go stale after the first rotation.

---

## 5. Verify

```bash
python3 -m pytest tests/unit/ tests/compliance/ -q      # no external services needed
python office_manager.py agents                         # lists all managed agents
curl -s http://127.0.0.1:5050/health
```

Then the credential health check, which is the fastest way to see what is actually wired:

```bash
curl -sN -X POST http://127.0.0.1:5050/api/execute/infra_check \
     -H 'Content-Type: application/json' -d '{"flags":{}}'
```

It reports pass/warn/fail per credential. Bank checks warn by design (manual MFA).

---

## 6. Seed operational data

```bash
python modules/om-manager/scripts/setup-om-db.py --refresh-vendors   # vendor contacts
python scripts/sync_portfolios.py                                    # portfolios + storage assets
```

Preventive maintenance needs `pm_templates` rows before `pm_scheduler` does anything —
with none, it runs daily and reports "No PM templates defined". Each template's
`applies_to` scopes it: empty/`all` for every site, `region:CA`, or a comma-separated
`project_co` list. Without a scope a template fans out to every site in the portfolio.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Config values read as `CHANGE_ME` | Edited the tracked copy | Put real values in `config/local/` |
| Code changes have no effect | Image is stale | `docker compose up -d --build` |
| Agent "Completed ✓" instantly, nothing ran | Server returned an error page, not SSE | Check `docker compose logs dashboard` |
| `invalid_grant` on a Google token | Refresh token expired or revoked | Re-mint, or switch to the service-account path |
| Browser opens then the script hangs | `webbrowser.open()` blocks on WSL | Fixed in `core/browser.py`; kill the browser child to unblock an old process |
| `must be owner of table` | DDL as `sipp_app` | Run as `psql -U postgres` |
| `no unique or exclusion constraint matching the ON CONFLICT` | Partial unique index | Repeat the index predicate in the `ON CONFLICT` clause |
| Run reports success but wrote nothing | `--dry-run` returns before the write | Do one live run on a narrow scope and confirm rows landed |
| LLM returns `None` with no error | API key unset | Set `GEMINI_API_KEY` or `llm.json` |
| `Port 5050 already in use` | Another dashboard instance | `pkill -f dashboard/app.py` |
