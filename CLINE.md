# CLINE.md — Cline Project Context

> **Repository:** `contosollc/sipp-office-manager`
> **Branch:** `main`
> **Status:** Open-source ready (sanitized, fresh git history)

> ### Picking up work
> **[docs/internal/OPEN_WORK.md](docs/internal/OPEN_WORK.md) is the backlog.** Every item there is
> known and deliberately unfinished, with the reason it was left and what "done"
> means. Start there rather than triaging from scratch.
>
> Read [CLAUDE.md](CLAUDE.md) first for the hard rules — config resolution,
> drafts-never-sends, the stale-image check, the curtailment never-bills rule.
> Several are counter-intuitive and each was written after a real failure.
>
> Item 1 in the backlog is **blocked on a human decision** and must not be
> automated past.
>
> **PR handoffs:** to review closed backlog work, use
> **[docs/internal/CLAUDE_REVIEW_PROMPT.md](docs/internal/CLAUDE_REVIEW_PROMPT.md)** — a self-
> contained prompt for reviewing PR #70 (items 2–5, closed 2026-08-06). The
> original Cline handoff is [docs/internal/CLINE_PROMPT.md](docs/internal/CLINE_PROMPT.md).

---

## Project Overview

AI-powered office automation platform for solar and renewable energy asset managers.
25 specialized agents — AR reconciliation, AP invoice intake, O&M dispatch, PPA invoicing,
cash management, bank downloads, PDF renaming, entity calendar, BESS monitoring, DSCR,
tax equity, sale-leaseback, contract ledger, REC tracking, curtailment, meter true-up, market feeds.

Deployable on GCP, AWS or Azure via Pulumi IaC. Configurable LLM provider (Gemini default).

---

## Configuration System

**Three-tier config resolution** via `core/config_loader.py`:

```
config/local/{name}.json  →  config/{name}.json  →  empty dict
   (real data, gitignored)   (CHANGE_ME template)     (fallback)
```

- **`config/local/`** — Real tenant business data (gitignored, never committed)
- **`config/*.json`** — Sanitized templates with `CHANGE_ME` placeholders (git-tracked)
- **`config/tenant.json`** — Per-deployment identity (project ID, domain, folders)

**Never hardcode** company names, emails, project IDs, or domains in source code.

**Never open a config path directly.** `ROOT / "config" / "x.json"` reads the
`CHANGE_ME` template and silently returns placeholder data. Use
`config_loader.get_config("x")`, `config_loader.config_path("x.json")`, or
`config_loader.module_config_path("<module>", "x.json")` for `modules/*` configs
(which live in `config/local/modules/<module>/`).

The dashboard routes are not exempt. On 2026-08-08 `admin.py::api_portfolios` and
`finance.py::api_asset_terms` read the tracked files directly, so Capital & Finance
→ Asset Terms loaded the `CHANGE_ME` project company instead of the real LLCs. Both
now use `config_loader.get_config()` (PR #87), pinned by
`tests/integration/test_api_v2.py::test_portfolios_uses_local_config_not_placeholders`.

---

## Key Architecture

- **25 agents** in `agents/` directory (inheriting from `base_agent.py`)
- **Flask dashboard** at port 5050 with 15+ sections
- **5 PostgreSQL databases**: `om_db`, `ar_db`, `ap_db`, `office_manager_db`, `finance_db`
- **DuckDB** for cross-database analytical queries
- **RAG layer** with pgvector for intent routing and SQL generation
- **Monitoring providers**: AlsoEnergy, Enphase, Tesla Fleet API
- **Storage providers**: Google Drive, GCS, S3 (auto-detected)
- **Secret providers**: GCP Secret Manager, AWS Secrets Manager, env vars

---

## Running the Full Test Suite

Follow these steps in order. Skipping step 1 is the single most common cause of a
confusing red run.

### 0. One-time setup

```bash
pip install --user --break-system-packages pytest-playwright   # `page` fixture for tests/e2e
cd tests/puppeteer && npm install && cd ../..                  # Puppeteer UI suite
```

Browsers are cached in `~/.cache/ms-playwright` and `~/.cache/puppeteer`. `.env.local`
must exist and contain a real `GEMINI_API_KEY` (the orchestrator tests call Gemini).

### 1. Point the test stack at port 15433 — NOT 15434

This matters and it is not obvious:

- `docker-compose.yml` = the **live local deploy**. Volume `postgres_data`, holds real
  tenant data, publishes **15433**.
- `docker-compose.test.yml` = the **throwaway** stack. Volume `postgres_test_data`,
  publishes **15434**.
- **Every Python test hardcodes 15433** — `tests/integration/conftest.py` even has a
  literal `psycopg2.connect(port=15433)` that no env var can override.

So an unmodified test run aims at the **live tenant database**, and integration tests
INSERT and DELETE rows there. Always stop the live stack and republish the test stack
on 15433:

```bash
cat > /tmp/pg-override.yml <<'EOF'
services:
  postgres:
    ports:
      - "127.0.0.1:15433:5432"
EOF

docker compose -f docker-compose.yml stop postgres
docker compose -f docker-compose.test.yml -f /tmp/pg-override.yml up -d --build
```

`docker-compose.test.yml` pins `name: sipp-office-manager-test`, so the test stack
lives under its own project name and can never reuse or replace the live stack's
`sipp-office-manager-postgres-1` container. **Never start the two compose files
merged** (`-f docker-compose.yml -f docker-compose.test.yml`) — that concatenates
`ports:` lists and one postgres container ends up bound to **both** 15433 and
15434, so the test DB silently answers on the live port. Exactly **one** host port
must be bound:

```bash
docker inspect sipp-office-manager-test-postgres-1 \
  --format '{{json .HostConfig.PortBindings}}'   # exactly one 5432->host mapping
```

Verify you are on the throwaway DB before proceeding — the live one has rows.
**Assert on the volume name + `site_registry` count; never on the port alone**
(the merged-stack bug bound the test volume to the live port):

```bash
# The test stack publishes 15434; the live stack owns 15433. Check the stack you
# are about to write to — the count, not the port, is the evidence.
PGPASSWORD=sipp_local psql -h 127.0.0.1 -p 15434 -U sipp_app -d om_db \
  -tAc "select count(*) from site_registry"     # 0 = test stack, 9 = LIVE, stop!
docker inspect sipp-office-manager-test-postgres-1 --format '{{range .Mounts}}{{.Name}}{{end}}'
# must print sipp-office-manager-test_postgres_test_data (the volume is prefixed
# with the COMPOSE PROJECT name, `sipp-office-manager-test`, not the directory
# name). If it prints sipp-office-manager_postgres_data you are on LIVE and
# integration tests will INSERT/DELETE real rows.
```

`tests/integration/conftest.py` defaults to **15434** for the same reason; set
`SIPP_TEST_DB_PORT` to point it somewhere else deliberately.

To back up the live DB before any risky work:
`DB_HOST=127.0.0.1 DB_PORT=15433 DB_USER=sipp_app DB_PASSWORD=sipp_local python3 scripts/db-backup.py --output ~/sipp-db-backups`

### 2. Run the stages

```bash
# Fast, no external deps
python3 -m pytest tests/unit/ tests/compliance/ -q
python3 -m pytest tests/test_no_business_data_in_configs.py -q

# Needs Postgres on 15433
python3 -m pytest tests/integration/ -q

# Needs the dashboard on :5050 — a plain script, NOT a pytest module
python3 tests/test_api_endpoints.py

# Needs Postgres + a real GEMINI_API_KEY (makes live Gemini calls, ~2 min)
python3 -m pytest tests/test_orchestrator.py tests/test_orchestrator_routing.py -q

# Browser E2E — needs the dashboard on :5050
HEADLESS=true node tests/puppeteer/test-all.js
DASHBOARD_URL=http://127.0.0.1:5050 DASHBOARD_API_KEY=test-api-key-local \
  python3 -m pytest tests/e2e -q --browser chromium

# Lint — must be clean
python3 -m ruff check .
```

**Dual-target (local + cloud) — added 2026-08-22.** The suite runs against the
**default cloud deployment** (`SIPP_TEST_TARGET=cloud`: stack `acme`,
`https://sipp-dashboard.<tenant-domain>`, production Cloud SQL) with one switch and
**no duplicated test files** — see `docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md`,
`tests/TARGET_MATRIX.md`, `tests/target.py`.

```bash
# Local baseline is unchanged and zero-flag (a bare `pytest tests/` behaves as
# before; conftest loads .env.local.test only for target=local).

# Opt-in READ-ONLY cloud pass. Bucket C suites skip (need the flag); bucket D
# suites skip (local-only). The production tripwire fails the run if row counts
# on site_registry / dashboard_users / runs change during the session.
SIPP_TEST_TARGET=cloud python3 -m pytest tests/ -q

# Bucket-C write pass — ONLY after human per-table sign-off (§9); never
# unattended.
SIPP_TEST_TARGET=cloud python3 -m pytest tests/ -q --allow-cloud-writes
```

### 3. Expected result

| Stage | Expected |
|---|---|
| `tests/unit/` + `tests/compliance/` | 1710 passed (local, measured 2026-08-17) |
| `tests/integration/` | 148 passed; `tests/integration/test_api_v2.py` specifically is 41 passed (measured 2026-08-08) |
| `tests/test_api_endpoints.py` | 55 checks: 2–6 skipped (2 auth skips always; the rest depend on DB contents), rest passed, 0 failed |
| orchestrator + routing | 55 passed, 0 skipped |
| Puppeteer | 52 passed (51 + 1 skipped when `runs`/`incident_tracker` are empty) |
| Playwright `tests/e2e` | 25 passed |
| whole-suite `pytest tests/` | **761 passed / 0 failed / 0 errors / 62 skipped** (measured 2026-07-30) |
| cloud-target `tests/unit/` + `tests/compliance/` | identical pass count (bucket A — target-independent) |
| cloud-target `SIPP_TEST_TARGET=cloud pytest tests/ -q` (no flag) | bucket B runs for real; bucket C & D suites **skip with a named reason** (§8.2) |

A whole-suite run is **expected to be green**. It used to be red (9 failed / 39 errors);
those were investigated on 2026-07-30 and all but one turned out to be real defects rather
than missing services — see [Environment-gated suites](#environment-gated-suites). Judge
against zero failures and zero errors. Any red is a regression: do not write it off as
environmental without reproducing the file **in isolation** first.

---

## Debugging Known Failure Patterns

### `database "finance_db" does not exist`
There are **five** databases, not four. `docker/init-db.sh` must create
`om_db ar_db ap_db office_manager_db finance_db`. If the volume was created before a
fix to that script, the change won't apply — the initializer only runs on an empty
data dir. Either recreate the volume or patch in place:
```bash
docker exec sipp-office-manager-postgres-1 psql -U postgres -c "CREATE DATABASE finance_db OWNER sipp_app;"
docker exec sipp-office-manager-postgres-1 psql -U postgres -d finance_db -c "CREATE EXTENSION IF NOT EXISTS vector;"
docker exec sipp-office-manager-postgres-1 psql -v ON_ERROR_STOP=1 -U postgres -d finance_db -f /docker-entrypoint-initdb.d/schema_postgres.sql
```

### `relation "storage_registry" does not exist` (or any table missing from only some DBs)
`schema_postgres.sql` declares a `vector()` column, and `init-db.sh` runs psql with
`ON_ERROR_STOP=1`. Without pgvector enabled in **that** database, the load aborts at
that statement and **every table after it is silently missing**. Check with
`select count(*) from pg_tables where schemaname='public'` — all five DBs must report
the same number (105). Fix: `CREATE EXTENSION IF NOT EXISTS vector` in every DB before
applying the schema.

### `400 API key not valid` from Gemini
`.env.local.test` ships `GEMINI_API_KEY=test` and `tests/conftest.py` loads it with
`override=True`. `tests/conftest.py` promotes the real key from `.env.local` when the
current value is a placeholder. Placeholders are enumerated in
`PLACEHOLDER_GEMINI_KEYS` (`""`, `test`, `test-key`, `test-key-for-unit-tests`,
`dummy`, `CHANGE_ME`) — a key that isn't in that set is treated as real and **will**
be sent to Google. If you add a new dummy value, add it to that frozenset in
`tests/conftest.py`, `tests/test_orchestrator.py`, and `tests/test_orchestrator_routing.py`,
or the LLM tests will fail with 400 instead of skipping.

### `SQLite database not found: db/office_manager_db.db`
Something unset `DB_HOST`, so `get_connection()` fell back to its SQLite path. Almost
always cross-test env pollution: `tests/unit/` runs against the no-`DB_HOST` path, and
mutating the env at conftest **import** time applies during collection and disables
Postgres for the whole session (this failed ~120 integration tests). Keep env changes
in a per-test autouse `monkeypatch.delenv` fixture — never at module scope.

### `Expected 200, got 500` on an AP or Drive-backed endpoint
The test stack does not mount `credentials/`, so Google calls raise
`DefaultCredentialsError`. Drive-backed endpoints degrade to a DB-only view with a
`storage_error` field rather than 500. If you see a fresh 500, check the container log
for the real exception: `docker logs sipp-office-manager-dashboard-1 | grep -o '[A-Za-z]*Error: [^\\]*'`.

### `Expected 200, got 429`
The login endpoint is rate-limited to 30/hour and the limiter is in-memory. Repeated
API-suite runs exhaust it. `docker compose -f docker-compose.test.yml restart dashboard`
clears it.

### A test asserts `CHANGE_ME …` or `port_1` / `Entity 1 LLC` and fails
The code now resolves configs local-first, so it reads **real** tenant values while the
test asserts the sanitized template (or vice versa). Fix the test to derive its
expectation from `config_loader.config_path(...)` / `module_config_path(...)` — never
hardcode either form. See the config rule in [CLAUDE.md](CLAUDE.md#never-open-a-config-path-directly).

### `<file>.json not found` under `modules/…`
Module business-data configs moved to `config/local/modules/<module>/`. Use
`config_loader.module_config_path("<module>", "<file>.json")`; the in-module path is
only a legacy fallback.

### Puppeteer: `Node is either not clickable` / a tab test passes but asserts nothing
`helpers.clickTab()` verifies the panel actually activated (`#tab-<key>` visible or the
nav item `.active`) and falls back to calling `switchTab(key)` directly, because a click
on a covered control silently does nothing and leaves every later assertion running
against the previous panel. If you add a tab, keep the `tab-` id prefix convention.
Panels also load data async — poll for the row you need instead of a fixed `sleep`.
Screenshots of failures land in `tests/screenshots/fail-*.png`.

### `Playwright Sync API inside the asyncio loop` / `asyncio.run() cannot be called from a running event loop`
Cross-test pollution, not a bug in the failing file — it passes when run alone. The
pytest-playwright plugin keeps its driver's asyncio loop alive in the main thread for the
whole session, so once `tests/e2e` has run, anything later that opens its own
`sync_playwright()` or calls a bare `asyncio.run()` dies. Fixes: build on the plugin's
`browser` fixture instead of a private `sync_playwright()` (see `page` in
`test_dashboard_ui.py`), or run the coroutine in a private thread when
`asyncio.get_running_loop()` succeeds (see `_sync` in `test_db_mcp_e2e.py`).
**Always confirm a failure reproduces in isolation before diagnosing it.**

### `fixture '<name>' not found` for something that was never a fixture
A plain helper is named `test_*`, so pytest collected it and tried to resolve its
parameters as fixtures. Rename the helper (`tests/test_gdrive_access.py::test_paths` →
`probe_paths`). Files that are scripts rather than pytest modules must keep every
top-level function off the `test_` prefix.

### A test hangs instead of failing
Something reached the network with no timeout. `test_db_mcp_e2e::t4` connected to the live
`powertrack-mcp.stem.com` and blocked past 300s. Point at a closed local port
(`http://127.0.0.1:9/`) unless the credential that would make the call meaningful is
present, and bound the call with `asyncio.wait_for(...)` so a stall fails loudly.

### An environment gate raises instead of skipping
A fixture that raises `RuntimeError` when a service is absent produces collection ERRORS
for every test that touches it — indistinguishable from a regression. `test_cloud_deploy.py`
contributed 31 errors to every local run this way. Gates must `pytest.skip(reason)`.
Watch for fixture-name collisions too: a local `base_url` fixture shadowed
`pytest-base-url`'s, and pytest-playwright requests `base_url` for every test, so all 31
tests in that file inherited a dependency on a Cloud Run URL — including 5 that only ever
needed gcloud. It is now `dashboard_url`.

### A test needs rows that no longer get seeded
`tests/seed-test-data.py` was deleted (it created every table in every DB and could
TRUNCATE production). Tests must seed what they assert, via a fixture that cleans up
after itself — see `seeded_run` in `tests/integration/test_api_runs.py`. Use a sentinel
value (`__SMOKE__`, `__runs_smoke__`) so cleanup can't touch real rows, and never seed
unconditionally into a populated table.

---

## Testing the File Renamer against Google Drive

The renamer does **not** work on local folders. `run()` calls `store.list_files(...)` on a
`GDriveFileStore`, so the `directory` argument is always a **Drive-relative path** beneath
the tenant base folder — `_RenameTest`, not `Example Capital/_RenameTest` and not `/home/...`.
It downloads each PDF to a temp file, extracts fields, and renames in place on Drive.

### 1. Preconditions

| Need | Check | If missing |
|---|---|---|
| Drive credential | `ls credentials/gdrive-token.json` | `python3 setup/auth-gdrive.py` |
| Real tenant storage config | `config/local/storage.json` with `gdrive_base_folder` set | copy `config/storage.json` and fill it in |
| `GEMINI_API_KEY` | in `.env.local` | required — the vision fallback reads scanned PDFs |
| `pdfplumber` | `python3 -c "import pdfplumber"` | `pip install --user --break-system-packages pdfplumber` |

**Auth precedence is not ADC**, despite what the `GDriveFileStore` docstring says.
`_build_service()` tries domain-wide delegation first when it is enabled
(`tenant.json` → `gmail_auth: "service_account"`), which is this tenant's mode. Only
when delegation is off does it fall through: `GDRIVE_OAUTH_TOKEN_FILE` →
`GOOGLE_APPLICATION_CREDENTIALS` → `credentials/sipp-runner-key.json` →
`google.auth.default()`.

The shared `credentials/gdrive-token.json` used to sit second in that chain and was
retired on 2026-08-17 (Drive moved to the service account). Everything after
`GDRIVE_OAUTH_TOKEN_FILE` is a **non-impersonating** service account, which has no
Drive storage quota: reads and shared-drive writes work, My Drive uploads fail with
`storageQuotaExceeded`. The OAuth token was what covered that, so `_build_service()`
now logs a warning naming the quota when it takes one of those branches — the API
error names a quota, not a credential, so the cause is not guessable from the failure.

`pytesseract` / `pdf2image` are **optional**. They are absent here and the renamer still
works: `pdfplumber` handles text PDFs and PyMuPDF (`fitz`) renders scanned pages for the
Gemini vision fallback.

### 2. Confirm Drive connectivity before renaming anything

```bash
python3 -c "
import json
from core.config_loader import config_path
from core.providers.storage.factory import get_storage_provider
cfg = json.load(open(config_path('storage.json')))
print('base folder:', cfg['gdrive_base_folder'])
store = get_storage_provider(cfg)
for f in store.list_files('_RenameTest', '*.pdf'): print(' -', f['name'])
"
```

Expect the base folder to print as the real tenant name. If it prints `CHANGE_ME`, the
caller bypassed `config_loader` — see the config rule in
[CLAUDE.md](CLAUDE.md#never-open-a-config-path-directly).

### 3. Dry run first — always

```bash
python3 modules/file-renamer/rename-workflow.py "_RenameTest" --dry-run --no-email
```

`--dry-run` previews every rename without touching Drive; `--no-email` suppresses the
summary email. Verified output shape against `_RenameTest` (4 PDFs):

```
Directory : _RenameTest (Google Drive)
Files     : 4
Mode      : DRY RUN — no files will be changed
  →  Lessor Lakeside 1.pdf
     → ExampleLeasing_LeaseInvoice_LakesideCCSolar_60001_July_2026.pdf
  →  Lessor 1.pdf
     → ExampleBank_LeaseInvoice_Unknown_5550067891_July_2026.pdf
     ⚠  Could not determine: entity
Would rename: 4   Already correct: 0   Total: 4
```

A `⚠ Could not determine: entity` line is an extraction-quality result, **not** a failure —
the field lands as `Unknown` and the file is still renamed. Check those before a live run.

Logs are written to `modules/file-renamer/logs/<YYYY-MM-DD>_rename.log` regardless of mode.

### 4. Live run

```bash
python3 modules/file-renamer/rename-workflow.py "_RenameTest" --no-email
```

Renames are **in place on Drive** and there is no undo. `unique_name()` only prevents
collisions by appending `_1`, `_2`; it does not protect against a wrong folder argument.
Omit `--no-email` only when you actually want the summary mailed.

### 5. Running it through office_manager (two sharp edges)

```bash
set -a; . ./.env.local; set +a
export DB_HOST=127.0.0.1 DB_PORT=15433 DB_USER=sipp_app DB_PASSWORD=sipp_local
python3 office_manager.py run file_renamer --path "_RenameTest"
```

- `.env.local` sets `DB_HOST=postgres` — the **docker-internal** hostname. From the host
  it must be overridden to `127.0.0.1:15433` or run-history logging dies with
  `could not translate host name "postgres"`.
- **`--dry-run` here does NOT mean the renamer's preview.** At the office_manager level it
  means *do not execute the agent at all* — it prints `[DRY RUN] Would execute: …` and
  stops. There is no way to reach the renamer's own dry-run through office_manager, so
  **always preview with the direct script invocation in step 3.** Use the office_manager
  `--dry-run` purely to confirm the argv it would pass:

  ```
  [DRY RUN] Would execute:
    /usr/bin/python3 .../rename-workflow.py _RenameTest
  ```

  If the folder is missing from that line, the path was dropped and a live run would
  rename the script default (from `config paths.renamer_staging`) instead.
- Pass the folder as `--path <folder>`. The **positional** form
  (`run file_renamer _RenameTest`) does **not** work: `request` is `nargs="+"` and swallows
  the folder into the routing string, so the agent runs with no path.

---

## Environment-gated suites

**Only one suite is genuinely environment-gated.** An earlier version of this section
listed seven files as "fail locally by design"; on investigation (2026-07-30) all but one
were real defects, and they are now fixed. Do not add a file here to silence it — a suite
belongs on this list only if it needs a service a workstation cannot have, and it must
`pytest.skip` with that reason rather than fail or error.

| File | Requires | Behaviour without it |
|---|---|---|
| `test_cloud_deploy.py` | a live GCP Cloud Run deployment | skipped, naming the deploy profile — **not** opt-in |

**No env-var gate (since 2026-08-12).** `tests/capabilities.py::cloud_dashboard_reason()`
decides: the suite runs when the deploy profile is `cloud` (or `SIPP_TEST_TARGET=cloud`
names the cloud stack as this session's target), and otherwise skips with that reason.
`SIPP_CLOUD_TESTS` is retired — it survives only as a historical example in
`tests/capabilities.py`'s docstring. Run it against the live stack with:

```bash
DEPLOY_PROFILE=cloud python3 -m pytest tests/test_cloud_deploy.py -v
```

It is deliberately **not** gated on `DASHBOARD_URL`, because the local Playwright e2e run
exports `DASHBOARD_URL=http://127.0.0.1:5050` and that would aim the cloud suite at the
local docker dashboard and pass — a false green, worse than the skip it replaced.

`tests/test_gdrive_access.py` is a **standalone script**, not a pytest module — it
collects 0 items. Run it directly (`python3 tests/test_gdrive_access.py`) when you need to
check Drive ADC.

### What those "environment-gated" failures actually were

Kept as a warning: every one of these looked environmental and none was.

| Was blamed on | Actually |
|---|---|
| `test_oem_sync`, `test_phase11_monitoring`, `test_tesla_powerwall` — "monitoring credentials" | `oem_adapter_ingest.py` (3 sites) and `scripts/sync_portfolios.py` read `ROOT/"config"/entities.json` directly, so they loaded the `CHANGE_ME` template: no Enphase entity, no `R1001` storage block, nothing to sync |
| `test_offset_touchpoints` — "tenant rows" | hardcoded `value_per_kwh("Entity 1 LLC")` expecting `0.21` — a sanitized-template placeholder that returns `None` for any real tenant |
| `test_dashboard_ui` (7 errors) | its own `sync_playwright()` collided with pytest-playwright's session loop |
| `test_db_mcp_e2e` (4 failures) | bare `asyncio.run()` under that same live loop; T4 also hung forever on a live external MCP URL |
| `test_gdrive_access` (1 error) | a helper named `test_paths(store, paths)` that pytest collected as a test |

---

## Automated guardrails

CI runs **on this machine, not on GitHub.** GitHub Actions is billed per minute
on a private repo, and this repo's `CI` workflow was disabled on 2026-08-23
after its jobs started aborting in ~4s on a billing failure. The checks were
worth keeping; the runner was not.

- `bash scripts/local-ci.sh` — the whole suite, one phase per former GitHub job:
  `lint`, `secrets`, `config`, `pulumi-syntax`, `aws-guards`, `providers`,
  `tests`, `audit`. `--fast` runs just the first three; `--list` shows them.
- `bash scripts/install-git-hooks.sh` — installs `pre-commit` (fast subset) and
  `pre-push` (full run) hooks. **Git does not version `.git/hooks`, so re-run
  this after a fresh clone** or the checks exist but never fire.
- `.gitleaks.toml` — rules for the `secrets` phase. It scans `git archive HEAD`,
  **never the working directory**: `gitleaks dir .` is right on a GitHub runner
  (which only has the checkout) but flags gitignored tenant data here — 85
  "leaks" on a tree with none in any tracked file (2026-09-24).
- `tests/test_no_business_data_in_configs.py` — validates tracked configs are sanitized
- `python3 -m ruff check .` — must be clean before commit. The rule set is pinned
  **explicitly** in `pyproject.toml` — do not remove that `select`: an implicit
  set follows ruff's defaults, which widened in 0.16 and turned `ruff check .`
  into 2810 findings on unchanged code (2026-09-24).
- `tests/test_no_github_ci.py` — asserts no `.github/workflows/*.yml` returns
  (that would silently restart billing) and that every local phase still exists.

---

## Deployment

```bash
# Local Docker
docker compose up -d --build

# Cloud (GCP)
python deploy.py --stack <your-tenant> --cloud gcp --action all

# Cloud (AWS)
python deploy.py --stack <your-tenant> --cloud aws --action up
```

Pulumi stack configs: copy `infra/gcp/Pulumi.example.yaml` to `Pulumi.<your-stack>.yaml`.

### GCP access without reauth — use the deployer key

**Never ask the user to re-authenticate gcloud for routine work.** The user's
own gcloud login and ADC expire on a Workspace session policy, and you cannot
complete the interactive reauth. Run GCP commands as the `sipp-deployer`
service account instead (no session policy, never expires):

```bash
export CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE="$PWD/credentials/gcp-deployer-key.json"
export GOOGLE_APPLICATION_CREDENTIALS="$PWD/credentials/gcp-deployer-key.json"
unset CLOUDSDK_AUTH_ACCESS_TOKEN   # outranks the key file if left set
gcloud run jobs list --region us-central1     # gcloud, pulumi, google-auth all use it
```

`deploy.py` and `scripts/cloud-deploy.sh` do this automatically when the key
exists — you will see `GCP: deploying as sipp-deployer@…`. If you instead see
`Reauthentication failed. cannot prompt during non-interactive execution`, the
key is missing or unusable: report that, don't loop on reauth. Only
`deploy.py --action reauth` / `scripts/wsl2-gcloud-auth.py` still refresh the
user's personal login, and only the user can run them. Do not print, copy or
commit the key. Decision record: `docs/internal/DECISIONS.md` (2026-10-19).

---

## Git Workflow Rules

1. All code development on dedicated non-main branches
2. Never commit directly to `main`
3. Push to `origin` after each meaningful commit
4. Open PR for review
5. Merge only after tests pass
6. `config/local/` is gitignored — real data stays local
7. Pulumi stack configs (`Pulumi.<stack>.yaml`) are gitignored
8. Credential files are gitignored (`credentials/`, `*.json` patterns)
9. **Run `bash scripts/local-ci.sh` before pushing** (or install the hooks with
   `bash scripts/install-git-hooks.sh` and let them do it). There is no GitHub
   Actions CI any more — the local run *is* the check, and `pre-push` is what
   makes "merge only after tests pass" true rather than aspirational.

---

## Open-Source Remediation

Completed 2026-07-28. See `docs/internal/OPENSOURCE_REMEDIATION_PLAN.md`.

- Git history reset via orphan branch (single clean commit, no old secrets)
- All tenant data externalized to `config/local/`
- Tracked configs sanitized with `CHANGE_ME`
- gitleaks + CI guardrails in place