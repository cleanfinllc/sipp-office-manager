# sipp-office-manager — Context for Claude / Claude Code

> **Open-source ready.** Repository has been sanitized of tenant-specific business data.
> Real tenant configs live in `config/local/` (gitignored). See [Configuration System](#configuration-system) below.

---

## What This Project Does

Gemini-powered orchestrator that supervises all solar asset management automation tools.
Routes natural language requests to the right agent, answers data questions from the agent
databases via DuckDB Text-to-SQL, **or** answers live-monitoring questions by running a
LangGraph ReAct agent against the AlsoEnergy PowerTrack MCP server.

**Three modes:**
- **Action mode** — Gemini classifies intent → selects agent(s) → runs them → Gemini reviews output → executive summary
- **Analyst mode** — Gemini generates SQL → DuckDB executes across all agent DBs → Gemini synthesizes plain-English answer
- **AE Live mode** — Gemini + LangGraph ReAct agent calls PowerTrack MCP tools (sites, alerts, hardware, charts) + a local `query_om_incident_tracker` tool to answer live solar-monitoring questions

---

## Configuration System (IMPORTANT)

This project uses a **three-tier config resolution** managed by `core/config_loader.py`:

```
Priority 1: config/local/{name}.json   ← Real tenant data (gitignored, NEVER committed)
Priority 2: config/{name}.json          ← Sanitized template with CHANGE_ME placeholders (git-tracked)
Priority 3: Empty dict + warning        ← Fallback if neither exists
```

**For development with real data:** Copy template configs to `config/local/` and fill in real values:
```bash
mkdir -p config/local
cp config/company-profile.json config/local/
# Edit config/local/company-profile.json with real company name, email, etc.
```

**Key config files:**
| File | Purpose |
|------|---------|
| `config/tenant.json` | Per-deployment identity: tenant_id, gcp_project_id, oauth_allowed_domain, gdrive_base_folder |
| `config/company-profile.json` | Company name, admin email, branding colors, timezone |
| `config/entities.json` | SPV/LLC entities with PPA rates, system sizes, bank mappings |
| `config/office-config.json` | Agent paths, LLM settings, schedule, notification email |
| `config/llm.json` | LLM provider + model config (gemini_api_key, llm_provider, embed_model) |
| `config/portfolios.json` | Holding companies / portfolios |
| `config/sites.json` | Physical sites per entity with addresses and GPS coordinates |
| `config/vendors.json` | O&M vendor contacts and site assignments |
| `config/banks.json` | Bank login URLs and account mappings (passwords never stored) |
| `config/plaid-config.json` | Plaid API credentials — gitignored, never commit real secrets |

**Module-level configs** (also gitignored when they contain business data):
- `modules/*/bank-config.json` — Full bank account details
- `modules/*/llc-email-config.json` — PPA invoice recipient emails
- `modules/*/vendor-contacts.json` — O&M vendor dispatch contacts
- `modules/*/site-to-llc.json` — Site name to LLC mappings

**Never hardcode** company names, emails, project IDs, or domains in Python source. Always read from `config_loader.get_config()` or `config/tenant.json`.

### Never open a config path directly

`ROOT / "config" / "entities.json"` is a **bug**, not a shortcut. Real tenant data
lives in `config/local/`; the tracked copy holds only `CHANGE_ME` placeholders, so a
direct read silently returns placeholder data with no error. Use one of:

| Need | Use |
|---|---|
| Parsed dict | `config_loader.get_config("entities")` |
| A `Path` (custom parsing, caching, mtime checks) | `config_loader.config_path("entities.json")` |
| A `modules/*` config | `config_loader.module_config_path("ar-checker", "ar-config.json")` |

`module_config_path` resolves `config/local/modules/<module>/<file>` first, then the
in-module path. This class of bug was fixed repo-wide on 2026-07-29 (`core/portfolio.py`,
`core/data_analyst.py`, `core/geo_clustering.py`, `core/llm_client.py`,
`core/providers/monitoring/factory.py`, `dashboard/app.py`, 15 module scripts) — and
again on 2026-08-08: `dashboard/admin.py::api_portfolios` and
`dashboard/finance.py::api_asset_terms` read the tracked files directly, so Capital &
Finance → Asset Terms showed the `CHANGE_ME` project company instead of the real LLCs.
Both now use `config_loader.get_config()` (PR #87). Don't reintroduce it.

Tests follow the same rule: derive expectations from whatever the resolver returns
rather than hardcoding tenant values, so the suite is valid against both a real
tenant and the sanitized template.

> `config_loader.save_config()` writes to **`config/local/`** (gitignored),
> never the tracked `config/` — fixed 2026-08-06 (OPEN_WORK.md item 4).
> Pinned by `tests/unit/test_config_save_local.py`.

---

## Architecture

```
office_manager.py            ← Main CLI entry point (all commands)
deploy.py                    ← Cross-platform deployment CLI
config_loader.py             ← Three-tier config loader (local/ → template → fallback)
config/office-config.json    ← Agent paths, LLM settings, schedule
config/tenant.json           ← Per-deployment identity
infra/
  gcp/__main__.py            ← Pulumi Python program — GCP infrastructure
  aws/__main__.py            ← Pulumi Python program — AWS infrastructure
  gcp/Pulumi.example.yaml    ← Template stack config (copy to Pulumi.<stack>.yaml)
core/
  config_loader.py           ← get_config(name) — three-tier resolution
  gemini_helper.py           ← Gemini API shared helper
  llm_client.py              ← LLMClient with _GeminiBackend (routing, review, SQL gen)
  router.py                  ← Intent → agent mapping
  supervisor.py              ← Reviews agent output
  data_analyst.py            ← DuckDB Text-to-SQL engine
  ae_analyst.py              ← LangGraph ReAct agent for live AE queries
  portfolio.py               ← Portfolio/entity resolution + value_per_kwh()
  providers/secrets/         ← Secret provider abstraction (GCP, AWS, env)
  providers/storage/         ← File storage (Google Drive, GCS, S3)
  providers/monitoring/      ← Monitoring providers (AlsoEnergy, Enphase, Tesla)
  providers/monitoring/local_overlay.py ← Rotated OAuth token store (seed → writable store)
  google_oauth.py            ← WSL2-safe / headless-safe consent flow
  google_delegation.py       ← Service-account (domain-wide delegation) for Gmail + Drive
  browser.py                 ← Non-blocking browser launch for auth flows
db/
  schema_postgres.sql        ← Authoritative DDL (source of truth — edit this)
  schema/                    ← Auto-generated per-DB files (run scripts/split_schema.py)
  connection.py              ← get_connection() — always returns PostgreSQL
scripts/
  split_schema.py            ← Splits schema_postgres.sql → db/schema/{om,ar,ap,...}_db.sql
dashboard/
  app.py                     ← Flask web dashboard (port 5050)
```

---

## The 25 Managed Agents

| Key | Schedule | What It Does |
|---|---|---|
| `file_renamer` | On demand | OCR-renames PDF financial documents |
| `ar_checker` | Tuesday 8 AM | Reconciles PPA invoices vs QBO bank deposits |
| `bank_downloader` | 10th of month | Downloads bank statements via Playwright |
| `cash_management` | 25th of month | Cash flow analysis for all solar LLCs |
| `ppa_invoicing` | 2nd of month | PPA invoicing pipeline for all LLCs |
| `om_manager` | Daily 7 AM | AlsoEnergy alerts → vendor-reported issues → triage → vendor dispatch |
| `om_weekly` | Monday 8 AM | Weekly O&M Excel report with $/kW-year benchmarking |
| `om_threads` | Daily 2 PM | Vendor reply thread monitoring |
| `ap_checker` | Monday 8 AM | Gmail AP invoice intake → classify → parse → file |
| `entity_calendar` | Daily 6 AM | Filing deadline tracking → Gmail reminders |
| `infra_check` | Daily 6:30 AM | Health-check all external API credentials |
| `storage_monitor` | Daily 7 AM | BESS asset monitoring (SOC cycling, availability) |
| `bess_sizing` | On demand | BESS sizing calculator (NPV/IRR comparison) |
| `debt_register` | On demand | Amortization scheduler and payment tracker |
| `tax_equity` | On demand | Partnership-flip tax equity engine |
| `sale_leaseback` | On demand | Sale-leaseback accounting engine |
| `dscr_monitor` | 5th of month | DSCR/CFADS/covenant compliance |
| `reserve_manager` | 5th of month | Debt service reserve account tracking |
| `lender_packager` | On demand | Lender compliance report generation |
| `pm_scheduler` | Daily 6:45 AM | PM templates → work orders → dispatch tickets |
| `contract_ledger` | Daily 6 AM | Contract & obligation ledger sync |
| `rec_tracker` | 9th of month | REC/SREC + MACRS depreciation tracker |
| `curtailment_tracker` | Monthly 5th | Generation-loss detection (record-only — never invoiced) |
| `meter_trueup` | Monthly 1st | Meter vs telemetry integrity watchdog |
| `market_feed` | Daily 6 AM | CAISO day-ahead LMP → daily averages (benchmarking only) |

---

## AI Prompts Are Tracked Config

Every prompt the platform sends lives in `config/prompts/<id>.md` (67 files):
YAML front matter (`id`, `task`, `description`, `variables`) and a body
rendered by `core/prompts.py` — a SANDBOXED Jinja2 environment with
StrictUndefined. A missing or undeclared variable raises; untrusted text (mail,
documents) is only ever a variable VALUE and is never re-parsed. There is **no
`config/local/prompts` override tier**: every instruction sent is reviewed in
git. Tenant facts (company, LLC and vendor names, aliases) are variables filled
from config at run time, so a tracked prompt names no tenant.

- `render()` returns `RenderedPrompt`, a `str` carrying `prompt_id` and the
  sha256 of the exact text. `llm_usage` logs both; the case agent's
  `agent_runs.prompt_hash` is the hash of the prompt actually sent, and
  `PROMPT_VERSION` is derived from it (a hand-bumped constant could be forgotten).
- **Hand an SDK an exact `str`: `core.prompts.plain()`.** google-genai silently
  DROPPED a `RenderedPrompt` system instruction and answered `400 Request has
  empty input` for a `RenderedPrompt` user turn (live, 2026-11-13) while the
  case agent reported `ok`. The Gemini, LiteLLM and langchain boundaries
  convert; `tests/unit/test_prompt_sdk_boundary.py` asserts `type(x) is str`,
  which is what a fake client can check.
- **No prompt text in Python.** `tests/support/inline_prompts.py` traces every
  LLM entrypoint's arguments back to literals (and catches the "You are …
  Return JSON" shape); `tests/unit/test_prompts_config.py` ratchets it at zero.
  Concatenating onto a rendered prompt counts — the case agent's tool list and
  investigate turn were appended in code until they became
  `om_case_agent_decide` / `_investigate` / `_investigate_user`.
- A prompt change is replayed against its predecessor before it ships:
  `scripts/eval_om_agent.py --prompt-ref main` (plus `--incident N`).

## Tenant Data Never Enters a Tracked File

`tests/unit/test_no_tenant_data_in_tracked_files.py` scans every tracked file
for the identifiers DERIVED from `config/local` (`tests/support/tenant_terms.py`:
LLC, site, vendor, customer and contact names, the tenant's domains, and full
account numbers). It skips on a clean clone, where there is nothing to look for.
It replaced a three-literal gitleaks rule that passed while 154 files named the
tenant. Tests, docs and comments use synthetic names (Pine Hollow, Fairhaven,
Maplewood, Heliodyne, Acme Pest …); code reads the real ones from config —
e.g. the AlsoEnergy site set is `config/local/modules/om-manager/ae-site-config.json`
(template: `modules/om-manager/ae-site-config.json`) and vendor → cost type is
om-config `vendor_type_map` via `core/om_vendor_types.py`.

**Config does not hold every private name, and the scan only knows what it is
told.** The first public commit (2026-12-08) passed this scan and still named
an AP law firm with its client and matter numbers, a vendor's technician, the
facilities inside two sites, real invoice numbers, Gmail message ids and billed
amounts: they live in the databases and the mailbox, and reached the tree
through incident notes in comments and "the real message" test fixtures. Three
rules came out of the review that found them:

- **A fixture copied from production is production data.** Change the names,
  the ids and the amounts before it is written into a test, a comment or a
  commit message; "real incident id" is not a reason to keep one.
- **List what config cannot derive** in the gitignored
  `config/local/tenant-scan-extra-terms.json` (matched as written, digits
  included), and tenant-flavoured stop words in
  `config/local/tenant-scan-generic.json`. Neither list is tracked: a list of
  the fragments of private names is itself a description of them.
- **A name wrapped across two comment lines is still the name.** The scan
  matches across whitespace and comment leaders; a site name split by a line
  break sat in two files while the literal match was green.

**A name scan over text files is not a review of the tree.** A second review
(2026-12-14) found what the scan above could not see, in a tree it had passed.
Each now has a check in the same test file, and
`tests/unit/test_tenant_scan_helpers.py` drives every helper with made-up data
so the checks are shown to find something on a clean clone too:

- **A document is read as a document.** Three real site names sat in PDF
  fixtures: a compressed PDF spells no name in its bytes, and several were read
  "as text" because their first 4 KB held no NUL. PDFs and Office files are
  text-extracted (`tenant_terms.document_text`); a binary nothing can read (an
  image) must be opened by a person and pinned by sha256 in
  `tests/support/reviewed_binaries.json`. That check runs everywhere.
- **A real value with the name changed is still the value.** Thirteen site
  locations were published with one constant added to every latitude and
  longitude (`shifted_copies` finds the offset; re-centring one cluster keeps
  its shape and is caught the same way). A reserve balance, a rate, a maturity
  date and five account endings were real under synthetic names. **Invent
  numbers, dates, coordinates and account suffixes; never adjust real ones.**
  `tenant_figures` matches a figure in any digit grouping (`12_345.67` =
  "12,345.67"), `account_suffixes` the last four digits where an account is
  written.
- **A pseudonym shares no word with the name it replaces.** Renaming the place
  and keeping the rest ("<Town> XY Solar LLC") keeps the part that identifies
  the entity; so does a vendor's everyday short name when config holds the
  long legal one. `short_phrases_of` derives those two-word pieces.
- **An integration is not a counterparty.** The code may name a bank whose
  portal it drives. It may not say which bank is a lessor or a lender, quote a
  lease number, or describe one project's economics in a docstring: the bank
  drivers stay, the relationship lives in config.
- **What exists only in a database or a mailbox is still invisible to the
  scan**: an account ending that appears only in a statement folder's name, an
  invoice number, an email subject. List them in the private extra-terms file
  when a fixture or a comment is written from production, which rule one above
  already forbids.

**A third pass (2026-12-14) removed what describes the tenant without naming
it**, and each rule again has a check or a derivation:

- **A template is a small invented example, never the real file rounded.**
  `config/examples/` listed the real entities in their real order under
  `CHANGE_ME` names: the sites per entity, the inverter count of every site,
  each system size and PPA rate within a few percent, each monthly payment,
  each vendor's trade and assignments. `tenant_terms.mirrored_records` compares
  every tracked template with its `config/local` counterpart record by record.
- **The shape of the portfolio is tenant data.** How many LLCs, sites, leases
  or megawatts, which states, how each entity is financed: a comment, a
  docstring, an example question or a prompt says "every LLC", "each site",
  "a site in another timezone". A test that needs a count builds its own rows.
- **A place is config, never a literal.** The inverter matrix grouped by three
  state codes written in the route and the page (a site anywhere else was
  filed under the first); it groups by whatever `site_registry.region` holds
  and a site with none is "Region not set"
  (`tests/unit/test_inverter_matrix_regions.py`). The AlsoEnergy client named
  two non-default timezones in code; it batches BinData by each site's
  `site_timezones` entry (`inverters_by_timezone`), and the sites whose
  inverters archive `KWHnet` are the config list `net_energy_sites`, which
  used to be inferred from one of those timezones.
- **A folder tree is config too.** Code, tests and docs name no folder of the
  tenant's Drive: the billing folder is ar-config `ppa_billing_base`, the rest
  is `storage.json` `paths`, and the Drive probes build their list from both.
- **A bank is an integration; what an account there is for is not.** The
  drivers stay; no comment or fixture says that an LLC's escrow or reserve
  sits at a named bank.

Internal working documents (handover prompts, review prompts, the change log,
open work) live in the gitignored `docs/internal/`. They quote incidents
verbatim and are not part of the public repository. Publishing is a fresh
single-commit repository, never a push of history: `docs/internal/PUBLISHING.md`.

## Dashboard — Rules From the 2026-11-13 GUI Sweep

A screen-by-screen production sweep found 29 defects (`tests/unit/test_gui_review_fixes.py`,
`tests/e2e/test_gui_review_fixes_browser.py`). The rules they left:

- **A KPI is a database question, never a count of the rows on screen.** AP
  Invoices counted its strip from a list capped at 200 ("Pending 24" vs 35).
  It reads `/api/ap/summary`.
- **A measurement carries its date, and old is labelled old.** Cash balances,
  reserve balances, the daily performance feeds and bank-deposit coverage all show
  an "as of" and a red stale marker (`staleBadge`); AR Aging states how far
  deposits are ingested, because "unmatched" only means "no deposit ingested yet".
- **Unknown renders as unknown.** No budget is "no budget set" (it was a green
  favourable variance); a logger total of 0 beside metered kWh is "unknown — no
  logger data" (it was -100%); the true-up writer stores NULL, not 0.
- **Files a job writes are read from the file store.** A Cloud Run job's
  `output/` is its own disk: every lender pack 404'd. `load_report_pack` serves
  `lender_reports/<name>` from the store; the job exits 2 if the upload fails.
- **Config edited at run time goes through `core/durable_config.persist`**, which
  mirrors it to the config bucket the entrypoint restores from. The AP vendor
  editor's saves were lost on every restart.
- **The page reads the API's field names.** Storage showed 0 kWh because the
  page read `capacity_kwh` and the table has `nameplate_kwh`; the debt balance
  was $0 because the query took the LAST schedule row (maturity), not the latest
  on or before today. Check a new panel against real rows, not an empty table.
- **Green means the agent did its job.** A mapped QBO cost type whose newest
  payment is older than `paths.qbo_max_gap_days` (default 90) makes
  `fetch-qbo-costs` DEGRADED — it had exited 0 on no new costs for 21 months, so
  `om_weekly` was green over an empty P&L input. An agent with nothing configured
  prints `SIPP_NOT_CONFIGURED: <why>` (`core/run_health.py`) and is recorded as
  `not_configured` (grey tile, no model review), never `success` — `rec_tracker`.
  Pinned by `tests/unit/test_agent_tiles_honest.py`.
- **Dates go through `fmtDay`; no `alert()`; every static `onclick` must name a
  function that exists** (two Refresh buttons called renamed functions — pinned).

## LLM Setup

Default: Google Gemini API. **Model and thinking level are chosen per TASK** in
`config/llm.json` → `tasks` (`default`, `routing`, `sql`, `summary`, `review`,
`ae_chat`, `terms_extract`, `terms_reconcile`, `covenants`); call sites name a
task (`task="covenants"`), never a model string, and `LLMConfig.task_settings()`
is the one lookup. Every task runs `gemini-3.5-flash-lite`; tasks differ only in
`thinking_level` (`minimal` by default, `low` for `sql`, `ae_chat` and
`terms_reconcile`). Gemini 3.x thinks by default and bills thinking as output, so an
unset level is a cost bug; `temperature`/`top_p`/`top_k` are ignored on 3.x and are
never sent. Each call logs `llm_usage` (task, model, prompt/output/thought tokens)
for cost attribution. `gemini-3.8-flash` was tried for review, covenants and asset
terms and dropped (2026-11-02): on a 4-suite benchmark lite at `minimal` matched or
beat it at roughly a third of the cost, more thinking on lite did not help, and
3.8's introductory price doubles on 2027-01-01. Re-measure before reintroducing a
larger model. OpenRouter is not
permitted in production code; `tests/unit/test_gemini_only_models.py` enforces
the approved-model list and that rule.

```bash
# Gemini (default)
export GEMINI_API_KEY="<your key>"

# OpenAI alternative
# config/llm.json: { "llm_provider": "openai", "llm_model": "openai/gpt-4o" }

# AWS Bedrock
# config/llm.json: { "llm_provider": "bedrock", "llm_model": "bedrock/anthropic.claude-opus-4" }
```

---

## Data Layer — Five Agent Databases (PostgreSQL)

| Schema | Database | Key Tables |
|---|---|---|
| `ar` | `ar_db` | `ppa_invoices`, `bank_deposits`, `ar_matches` |
| `ap` | `ap_db` | `invoices` (fetched → pending → approved → filed) |
| `om` | `om_db` | `site_registry`, `inverter_registry`, `incident_tracker`, `vendor_contacts`, `pm_templates`, `pm_schedule`, `pm_work_orders`, `qbo_class_aliases`, `storage_registry`, `bess_daily_summary` |
| `office_manager` | `office_manager_db` | `runs`, `routing_log`, `bank_downloads` |
| `finance` | `finance_db` | `debt_instruments`, `dscr_results`, `reserve_accounts`, `depreciation_schedule` |

The short names above are the keys `db/connection.py` accepts —
`get_connection("finance")` → `finance_db`. They are connection keys, not
Postgres schemas: every table lives in each database's `public` schema.

Cross-database joins work via DuckDB:
```sql
SELECT p.project_co, SUM(p.total_amount) AS revenue, SUM(c.amount_usd) AS om_cost
FROM ar.ppa_invoices p
LEFT JOIN om.invoice_history c ON p.project_co = c.project_co
GROUP BY p.project_co
```

### Asset Terms apply spans three databases

`agents/terms_ingestion.py::apply_proposals` writes to owner tables in **three
separate Postgres databases** — `office_manager_db` (contracts), `om_db`
(PPA rates/guarantees), and `finance_db` (debt/sale-leasebacks/tax-equity).
Each proposal is dispatched onto the connection that owns its target table
(`TARGET_DB` in `terms_ingestion.py`), and every table in `SECTION_MAP` must
declare its owning database there. A new field cannot be added to
`SECTION_MAP` without a corresponding entry in `TARGET_DB` — this is pinned by
`tests/unit/test_terms_ingestion_apply_router.py`. The routing rule is:
`contracts` / `contracts.terms` → `office_manager`,
`om.ppa_rate_schedule` / `om.ppa_production_guarantees` → `om`,
`finance.*` → `finance`.

**`sale_leasebacks` has two writers, and one of them replaces the row.**
`scripts/sync_finance_terms.py` rebuilds each lease from `config/leases.json`
with a DELETE + INSERT, while `terms_ingestion.py::_apply_slb` writes
`security_deposit` and `site_label` from human-approved contract extractions —
columns `leases.json` does not carry. The sync therefore reads those two
columns before the DELETE and carries them into the INSERT; without that,
every sync silently reset an approved security deposit to NULL. Any new
Asset-Terms-owned column on that table must be added to the carry list.

**A proposal marked `applied` is not proof a value landed.** Every apply helper
must either write the proposal's own value or raise — an UPDATE that matches no
row, or an INSERT whose column defaults swallow the field, reports success and
stores nothing. `qa_check` exists to catch exactly this and so counts rows in
the **owner tables** (`OWNER_TABLE` → `TARGET_DB`), not applied proposals;
counting its own bookkeeping would agree with itself by construction.

---

## All Commands

```bash
# Agent actions (natural language)
python office_manager.py run "run the AR check for the last 3 months"
python office_manager.py run "download this month's bank statements"

# Agent actions (direct key)
python office_manager.py run ar_checker --months 3 --dry-run
python office_manager.py run file_renamer --path "Staging"

# Data analyst
python office_manager.py analyze "what was PPA revenue in January 2026?"

# AE live monitoring
python office_manager.py ae "list sites with active alerts right now"

# Warehouse
python office_manager.py warehouse build

# Deployment (new tenant)
python deploy.py --stack <your-tenant> --cloud gcp --action all
```

---

## Testing

**Full procedure, including how to debug each known failure pattern: [CLINE.md](CLINE.md#running-the-full-test-suite).**

```bash
# No external deps — safe anywhere. The Graph storage round-trips in
# test_provider_abstractions.py inject fakes and do NOT need msgraph; the SDK is
# the optional extra in requirements-graph.txt, needed only by the live Graph
# suites in tests/live/ (and to actually reach OneDrive/SharePoint at runtime).
python3 -m pytest tests/unit/ tests/compliance/ -v
python3 -m pytest tests/test_no_business_data_in_configs.py -v   # config sanitization

# Everything else needs Postgres on 127.0.0.1:15433 + the dashboard on :5050.
# NOTE: 15433 is also what the LIVE local deploy publishes, and these tests
# INSERT/DELETE rows — stop the live stack first and point the test stack there.
docker compose -f docker-compose.yml stop postgres
docker compose -f docker-compose.test.yml up -d --build   # then republish pg on 15433
# The test volume (postgres_test_data) PERSISTS, and init scripts run only on an
# empty one, so its schema falls behind HEAD. Upgrade it before reading a
# failure as a regression (2026-11-30: om_db at 0020 vs 0032 caused 30 failures):
#   DB_HOST=127.0.0.1 DB_PORT=15434 DB_DDL_USER=postgres DB_DDL_PASSWORD=<root pw> \
#     DB_USER=postgres DB_PASSWORD=<root pw> PROJECT_ID=local python3 scripts/db_migrate.py upgrade head
python3 -m pytest tests/integration/ -v
python3 tests/test_api_endpoints.py                        # standalone script, not pytest
python3 -m pytest tests/test_orchestrator.py tests/test_orchestrator_routing.py -v
# .env.local.test pins DB_PORT=15433 with the TEST stack's password. When the
# local DR copy is what answers on 15433 the six database tests fail to log in;
# leave it running and name the throwaway stack instead:
#   SIPP_TEST_DB_PORT=15434 python3 -m pytest tests/test_orchestrator.py tests/test_orchestrator_routing.py -v

# Browser E2E
HEADLESS=true node tests/puppeteer/test-all.js             # needs: cd tests/puppeteer && npm install
python3 -m pytest tests/e2e -v --browser chromium          # needs: pip install pytest-playwright
# A host without Chromium's system libraries (`libnspr4.so: cannot open shared
# object`) cannot launch the browser and needs sudo to fix. The two
# self-contained page tests (test_ap_refresh_active_view_browser.py,
# test_csrf_refresh_browser.py) serve dashboard.html from a route handler and
# need no server, so run them in the official image instead:
#   docker run --rm -v "$PWD":/repo:ro -w /repo mcr.microsoft.com/playwright/python:v1.63.0-noble \
#     bash -c "pip install -q --break-system-packages pytest jinja2 playwright==1.63.0 && \
#     python -m pytest tests/e2e/test_ap_refresh_active_view_browser.py tests/e2e/test_csrf_refresh_browser.py \
#     -p no:cacheprovider --noconftest -o addopts=''"
# On such a host they SKIP with a named reason rather than erroring.
```

Per-suite baseline measured 2026-08-11 with **W1–W4 and W7 all merged**, against
the live local stack (Postgres 15433 live / 15434 test, dashboard 5050 rebuilt
from HEAD):

| Suite | Result |
|---|---|
| `pytest tests/unit/ tests/compliance/ -q` | **1710 passed** (measured 2026-08-17, W13 remediation) |
| `pytest tests/ -q` — **no exclusions, no opt-ins** | **1819 passed / 0 failed / 31 skipped** (~16 min) |
| `TERMS_INGEST_INTEGRATION=1 pytest tests/integration/ -q` | **172 passed** |
| `pytest tests/test_orchestrator.py tests/test_orchestrator_routing.py -q` | **56 passed / 0 skipped** (~3 min — real LLM calls) |
| `python3 tests/test_api_endpoints.py` | **53 passed / 0 failed / 2 skipped** |
| `HEADLESS=true node tests/puppeteer/test-all.js` | **55 passed / 0 failed** |
| `python3 -m ruff check .` | **0** |
| gitleaks, tracked files | **0** (16 `dir`-mode hits, all in `__pycache__`/gitignored logs) |

**Dual-target (local + cloud) — added 2026-08-22.** Every suite that can
meaningfully run against the **default cloud deployment** (stack `acme`,
`https://sipp-dashboard.<tenant-domain>`, production Cloud SQL) runs there with one
switch, and **no test file is duplicated for the second target** (design +
classification: `docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md`, `tests/TARGET_MATRIX.md`,
`tests/target.py`).

```bash
# Local baseline is unchanged and zero-flag — a bare `pytest tests/` behaves
# exactly as before (tests/conftest.py loads .env.local.test only for local).

# Opt-in READ-ONLY pass against the production dashboard + Cloud SQL (bucket B).
# Bucket C suites SKIP (need --allow-cloud-writes); bucket D suites SKIP
# (local-only by design). A production tripwire fails the run if the row counts
# of site_registry / dashboard_users / runs change between session start/end.
SIPP_TEST_TARGET=cloud python3 -m pytest tests/ -q

# Bucket-C write pass — ONLY after a human reviews the bucket-C table in
# tests/TARGET_MATRIX.md and signs off per-table (§9). Never run unattended.
SIPP_TEST_TARGET=cloud python3 -m pytest tests/ -q --allow-cloud-writes

# Identical local behavior, made explicit (what a bare run already does):
SIPP_TEST_TARGET=local python3 -m pytest tests/unit tests/compliance tests/integration -q
```

Cloud-target expectations (verified live 2026-08-22 against the acme deployment —
dated parallel to the local table above; the local table above remains intact):

| Suite | Cloud-target status (verified) |
|---|---|
| `tests/unit/ tests/compliance` | **1969 passed / 4 skipped** (bucket A; equals the branch's local count — the 1710 row above is the dated 2026-08-17 snapshot, the suite has grown since). |
| `test_api_endpoints.py` (standalone) | **48 passed / 0 failed / 7 skipped** (~12s after IAP warm-up); write groups (admin seed, run delete, AP dismiss/retry, inbox-import, agent execute, logout) skip with §6 reasons. |
| `test_api_endpoints.py + test_orchestrator(+routing) + tripwire` (pytest, in-session) | **73 passed / 8 skipped / 0 failed / 0 errors** — the bucket A/B matrix session; CLI-smoke `site_registry` seeding and run-delete/AP-write groups are bucket-C named skips. |
| `test_cloud_deploy.py` | **31 passed in 495.53s under `SIPP_TEST_TARGET=cloud`** (verified 2026-08-22; matches the documented 31/31 baseline shape). Executes real Cloud Run jobs by design (creates `runs`) — run it in its own session, separate from the tripwire. |
| `tests/integration/`, `test_orchestrator.py::TestRealDBQueries` | skip — bucket C, named "without --allow-cloud-writes" reason |
| bucket-D financial writers | skip — bucket D, local-only by design |
| `test_cloud_prod_tripwire.py` | arms; read-only `count(*)` before/after on `site_registry` / `dashboard_users` / `runs` |

Run forms (reproducible in `tests/TARGET_MATRIX.md`):

```bash
# Bucket A/B + tripwire (deploy suite excluded — it legitimately creates runs):
SIPP_TEST_TARGET=cloud python3 -m pytest \
  tests/unit tests/compliance tests/test_api_endpoints.py \
  tests/test_orchestrator.py tests/test_orchestrator_routing.py \
  tests/test_cloud_prod_tripwire.py -q
# Standalone API script against the same target:
SIPP_TEST_TARGET=cloud python3 tests/test_api_endpoints.py
# Deploy suite, its own session:
SIPP_TEST_TARGET=cloud python3 -m pytest tests/test_cloud_deploy.py -q
```

**Do not** run `--allow-cloud-writes` against production until the bucket-C
table in `tests/TARGET_MATRIX.md` has explicit per-table sign-off. The flag
existing is not an agreement to use it.

The unit count moves in both directions as work lands and is **not** a
monotonic score: W7 took it 877 → 920, then W3 retired legacy mail test files
and W1's follow-up added `test_migration_stamp_ddl_role.py`, netting 908. W9
(2026-08-11) restored `test_internal_subject_prefix.py` (ported to MailProvider
— the legacy `core/providers/email/` package it tested was deleted in W3.6) and
extended `test_mail_provider_selection.py` to the tenant.json switch + zero-`_svc`
ratchet, reaching 1040. The W9 review pass then took it to **1142**: the
consumer guards became per-file parametrized over a DERIVED list (5 hand-written
files → 15 discovered ones), `tests/unit/test_mail_html_body.py` was added for
the `html_body` leg that had shipped with none, and the weak duplicate of
`test_vendor_dispatch_subject_is_left_alone` was deleted — it inspected every
line of the function *except* the return expression that builds the subject, so
reinstating `SIPP | ` inside the f-string left it green.
Live validation then took it to **1162**: `SIPP_MAIL_PROVIDER` precedence pins,
`tests/unit/test_infra_check_mail_backend.py` (the mail health check follows the
backend switch), and header-casing pins for the defect the live Gmail suite found.
W11 added 7 (1169), and its review pass added 46 more (**1215**) across
`test_mail_body_fidelity.py`, `test_mail_query_translation.py` and
`test_mail_thread_recovery.py`.
Re-measure before treating a lower number as a regression.

A whole-suite run is **1819 passed / 0 failed / 31 skipped**, measured
2026-08-12 with **NO exclusions and NO opt-ins** — plain
`python3 -m pytest tests/ -q`. At the time, the only skip was
`test_cloud_deploy.py`, gated on `DEPLOY_PROFILE`. Since 2026-11-30 it runs
in a plain shell whenever the tenant's stack is GCP and gcloud is signed in
(see *Expected skips*); 31/31 measured that way. The whole-suite
run takes ~16 minutes, which is longer than a 10-minute command timeout; run
it in the background rather than trimming it to fit.

**A test that only passes on a virgin database is not passing.**
`test_api_admin.py::test_create_user_success` asserted `201` against a FIXED
email, so it succeeded on a database's first-ever run and returned
`409 CONFLICT` on every run after. Its session cleanup fixture was supposed to
remove the row and never did: no `conn.commit()` (so the DELETE rolled back on
close — the same silent rollback as DDL under the wrong role) wrapped in
`except Exception: pass`. `test_deactivate_existing_user` had the identical
defect with a softer symptom — two `if` guards let it skip its real assertion
and stay green while exercising nothing. Both now use a per-run unique email
(keeping the `_integration@example.com` suffix the cleanup matches), and the
fixture commits and reports failure instead of swallowing it.

It used to require `--ignore=tests/test_dashboard_ui.py`: pytest-playwright's
driver keeps an asyncio loop alive for the whole session, and `_graph_base::_run`
called `run_until_complete` on the CALLING thread, which cannot start there when
another loop already is (19 failures in `test_provider_abstractions.py`, none
when that file ran alone). The bridge now owns a daemon thread and submits work
with `run_coroutine_threadsafe`, so it does not care what the caller's thread is
doing; the refusal is keyed on re-entry from the bridge's OWN loop, which is the
only case that deadlocks. Fixed 2026-08-12, OPEN_WORK §11d.

**Do not "helpfully" re-add an `--ignore` to make a run look clean.** And do not
describe a run as covering everything unless the command carries no `--ignore`,
`-k` or `--deselect` — that claim was made once here while two directories were
still being skipped, and one of them (`tests/e2e`, a second pytest-playwright
suite) was the exact case most likely to break.

**A whole-suite run shares one process; a test must leave it as it found it**
(2026-11-30: ~60 tests passed alone and failed in `pytest tests/`):

- **No bare `asyncio.run()` in a test** — once pytest-playwright's loop is
  running it raises. Use `tests.support.aio.run_coro` (a coroutine) or
  `run_in_thread` (a sync script entry point that calls `asyncio.run` itself).
  Pinned by `tests/unit/test_no_bare_asyncio_run_in_tests.py`.
- **A browser test reuses pytest-playwright's driver**
  (`tests.support.browser.chromium`); a second `sync_playwright()` is refused
  inside its loop.
- **Nothing loads `.env.local` at import.** `rename-workflow.py` and the
  `tests/capabilities.py` probes put every secret in it — and
  `DEPLOY_PROFILE=cloud` — into every later test, so the scheduler test
  registered zero jobs. Scripts load it under `__main__`; probes load only
  their own prefix.
- **`monkeypatch.delenv(k, raising=False)` on an absent key records no undo**,
  so a value the code under test then exports survives the test. The
  credential variables product code exports are registered by an autouse
  fixture in `tests/conftest.py`.
- **A module global a test sets goes through `monkeypatch.setattr`**
  (`dashboard.app._AUTH_ENABLED` was set and left set).

**A test that substitutes its own async driver is not testing the bridge.**
`test_mail_html_body.py` and `test_internal_subject_prefix.py` each replaced
`_run` with `asyncio.run(...)`, reintroducing the very fragility the bridge
removes, so they failed for a reason unrelated to what they assert. Drive the
real `_run`.

`/api/ap/inbox-triage` times out on the **first** call after a container
restart — it walks Drive uncached — so the API script can report 51/2/2 on a run
immediately following a rebuild. Re-run it; a warm second run is 53/0/2. That is
a cold start, not a regression, and it is the only known flake in that script.

Baseline for a whole-suite `pytest tests/` run:
**1141 passed / 0 failed / 0 errors / 35 skipped** (measured 2026-08-04 against the
live local stack — `docker compose up -d`, Postgres on 15433, dashboard on 5050).
The previous line read 761/0/0/62 measured 2026-07-30 against the test stack.

This baseline is green, and any red is a regression. It previously read
"9 failed / 39 errors, all environment-gated" — that was wrong. On investigation every
failure but one was a real defect (direct `config/` reads that loaded `CHANGE_ME`
placeholders, hardcoded sanitized-template values, a Playwright/asyncio session-loop
collision, a helper named `test_*`, an unbounded network call, and a fixture that raised
instead of skipping). Only `test_cloud_deploy.py` genuinely needs a service a workstation
lacks, and it now skips. **Reproduce a failing file in isolation before calling it
environmental** — 11 of those failures did not reproduce alone.

### Expected skips — approve these, do not fix

**Nothing is opt-in any more (2026-08-12).** Every suite that used to sit
behind an env var (`GMAIL_LIVE`, `GRAPH_LIVE`, `SIPP_CLOUD_TESTS`,
`TERMS_INGEST_INTEGRATION`, `--live`) now runs whenever its prerequisites are
actually present, decided by `tests/capabilities.py`. An env var is still
honoured as an **override** — point at a different mailbox or endpoint — but
never as the switch that decides whether a suite runs at all. That distinction
is the whole lesson: three of those five gates were introduced by assistant
commits, and opt-in coverage is coverage that does not run. The Gmail live
suite sat unexecuted from the day it was written and found three real defects
the first time it ran; `test_db_mcp_e2e`'s T5 skipped for a credential it
already had.

`capabilities.py` returns `""` when a suite can run, or a short reason when it
cannot — so the skip names the missing thing (`gcloud has no active account`)
instead of an instruction to set a flag.

**Since the W5 cutover (2026-08-14) CLOUD RUN IS PRODUCTION**
(the public dashboard domain — stack config `sipp:dashboardDomain` — behind
IAP; 24 Cloud Scheduler triggers
live; local Docker runs only `bank_downloader` + bess_sizing under
`DEPLOY_PROFILE=cloud`, writing to Cloud SQL through a compose
`cloudsql-proxy` sidecar; local Postgres is the DR/dev copy).

**A live suite runs for the cloud this tenant deploys on and skips for the
others** (`tests/capabilities.py::deployed_cloud_provider`). That is the cloud
whose `infra/<cloud>/Pulumi.<stack>.yaml` exists for the stack (`acme` →
`gcp`), and the answer is the same under either `SIPP_TEST_TARGET`.
- The Cloud Run suite (`test_cloud_deploy.py`) therefore runs from a plain
  shell whenever gcloud has an active account. It skips only, naming the
  reason, when gcloud is not signed in or the tenant is on another cloud.
  Under `DEPLOY_PROFILE=cloud` a missing login is a FAILURE, because there the
  suite is what proves the deployment works.
- The Microsoft Graph suites skip on a GCP tenant even when Azure credentials
  are present.

Until 2026-11-30 the cross-cloud gate fired only under `SIPP_TEST_TARGET=cloud`,
and the Cloud Run suite skipped on any shell without `DEPLOY_PROFILE=cloud`, on
the pre-cutover premise that the compose stack was production. A plain run
therefore failed 27 Graph tests against a torn-down Azure tenant and never
exercised the platform this tenant runs on. Pinned by
`tests/unit/test_cloud_gates.py`.

The Cloud Run suite RUNS the production `sipp-infra-check` and
`sipp-entity-calendar` jobs once each. Every whole-suite run now does too, and
a run that includes it adds rows to production `runs`.

Measured from a plain shell 2026-11-30: 31/31 in 4m42s.

That gate deliberately ignores `DASHBOARD_URL`. The local Playwright e2e run
exports `DASHBOARD_URL=http://127.0.0.1:5050`, so honouring it would point the
CLOUD suite at the LOCAL dashboard and pass — a false green, worse than the
skip it replaces.

| Suite | Runs when | Status here |
|---|---|---|
| `tests/live/test_gmail_live.py` (22) | the mail factory can reach Gmail for the purpose | **runs — 22/22.** Gmail is the DEFAULT backend and had no live coverage until 2026-08-11. This tenant sets `gmail_auth: "service_account"`, so there are NO token files — a missing `credentials/token-om.json` is the expected state, never a reason to call the suite unrunnable. |
| `tests/live/test_graph_mail_live.py` (24) | the tenant deploys on Azure (`deployed_cloud_provider`), plus Azure app-only creds and `TEST_GRAPH_MAILBOX` (`.env.graph.local` auto-loaded) | **skips on this GCP tenant** (was 24/24 while the W10 Azure tenant existed). `/me` is unusable app-only, so the mailbox must be named. |
| `tests/live/test_graph_live.py` (5) | the tenant deploys on Azure, plus Azure app-only creds and msgraph installed | **skips on this GCP tenant** (was 5/5 against SharePoint root). |
| `tests/integration/test_terms_ingestion_api.py` (4) | the `office_manager` database is reachable | **runs — 4/4.** It writes rows, so DB reachability is the honest gate. |
| `tests/test_plaid_config.py` live (3) | real Plaid credentials configured | **runs — 18/18 for the file.** The live checks are READ-ONLY (balances / account listings); no money moves. |
| `tests/test_db_mcp_e2e.py` T5 (1) | a usable PowerTrack token **and** an LLM key | **runs — 5/5.** Was gated on `MCP_POWERTRACK_URL`, which is only an override: `llm.json` has carried the URL all along and the token lives in a FILE. Gate the credential, not the override — and include the LLM key, or the skip becomes a failure in a bare shell. |
| `tests/test_cloud_deploy.py` (31) | the tenant deploys on GCP and gcloud has an active account (or `DEPLOY_PROFILE=cloud`, where a missing login FAILS) | **runs — 31/31 from a plain shell** (2026-11-30). Mostly read-only; it executes `sipp-infra-check` + `sipp-entity-calendar`. |

It was 61. The other 26 were `tests/storage/test_gdrive_access.py`, skipping because
`conftest.GDRIVE_BASE_FOLDER` was pinned to the sanitized `"Your Company"` while the
tenant's folder is whatever `tenant.json` says. The fixture could not find it and
skipped — silently, on every run since the scrub, so the Drive suite had **never
executed**. A skip reads as "environment unavailable"; this was "test looking for the
wrong name". Base folder, PPA paths and bank paths are now derived from
`tenant.json` / `entities.json` / `bank-config.json`, and all 28 pass.

**A skip is not automatically fine.** Check the reason names a genuine external
gate (a credential, an opt-in env var) and not a placeholder the resolver should
have supplied.



Against the local Docker test stack, the orchestrator suite has **no** expected skips —
T13/T14 seed the entities they assert (see below). The only expected skips are in
`tests/test_api_endpoints.py`:

| Test | Skip reason | Deterministic? | Why it's expected |
|---|---|---|---|
| `POST /api/auth/login with invalid key returns 401` | `auth bypass active in this deployment` | Yes | Test stack sets `DASHBOARD_REQUIRE_AUTH=0` (`docker-compose.test.yml`). Runs only where auth is enforced. |
| `GET /api/agents without auth returns 401/302` | `auth bypass active in this deployment` | Yes | Same gate. |
| `GET /api/run/<id> returns run detail` | `no runs in DB` | No | Fires only when `runs` is empty. |
| `GET /run/<id> returns HTML detail page` | `no runs in DB` | No | Same. |
| `DELETE /api/runs/delete/<id> deletes a run` | `no runs to delete` | No | Same. |
| `POST /api/ap/dismiss dismisses an invoice` | `no dismissable invoices` | No | Fires when no AP invoice is in a dismissable status. |

**Verification rule for Claude Code:** the two auth skips always appear under
`DASHBOARD_REQUIRE_AUTH=0`; the four data-dependent ones appear or not according to DB
contents, so the script's skip count legitimately ranges **2–6**. Any skip *outside* this
table — in any suite — is a regression to investigate, not to approve.

**Never return early from a check body in `tests/test_api_endpoints.py`.** The `test()`
wrapper counts a normal return as a pass, so an early `return` reports an assertion that
never ran as green. Call `skip("reason")` instead — it raises `_Skip`, which `test()`
counts separately. Four checks (including both auth tests above) were silently
self-reporting as passes until 2026-07-29.

**T13/T14 seed rather than skip.** `tests/test_orchestrator.py::tenant_entities` inserts
every entity from the resolved `entities.json` into `site_registry` and deletes only the
rows it inserted, so both tests assert for real on a throwaway DB and leave a populated
tenant DB untouched. T13's expected LLC count is derived from config, never a literal.
An earlier version skipped when the DB didn't already hold the tenant dataset, which made
both tests no-ops on every local stack.

### Automated Guardrails

- **`.gitleaks.toml`** — Secret scanner config, used by `scripts/local-ci.sh`'s
  `secrets` phase (scans an export of the tracked tree) and available for
  pre-commit hooks
- **`scripts/local-ci.sh`** — the repo's CI, run locally. Replaces the former
  `.github/workflows/` jobs; GitHub Actions is deliberately not used (billed per
  minute on a private repo)
- **`tests/test_no_business_data_in_configs.py`** — Ensures tracked configs only contain CHANGE_ME

---

## Local Deploy (Docker Compose)

> **Since the W5 cutover (2026-08-14) this stack is no longer production.**
> Production is GCP (Cloud Run + Cloud SQL, IAP-fronted public dashboard).
> Locally, compose runs `bank_downloader` (Local Services) + bess_sizing under
> `DEPLOY_PROFILE=cloud`, pointed at Cloud SQL via the `cloudsql-proxy`
> sidecar (`COMPOSE_PROFILES=cloud` + `DB_CONTAINER_HOST=cloudsql-proxy` in
> `.env`); the local Postgres container is the DR/dev copy, refreshed by
> `scripts/cloud-backup.sh` dumps. A fresh tenant without a cloud deployment
> still gets the classic local-production behavior by leaving those keys
> unset.
>
> **The local scheduler under `DEPLOY_PROFILE=cloud` registers only
> `cloud_run: false` agents** (today: `bank_downloader`). Its five platform
> jobs (warehouse, OEM sync, KPI compute, KPI backfill, daily digest) each have
> a Cloud Run twin (`scheduler.PLATFORM_CLOUD_TWINS`) and are skipped too; until
> 2026-12-02 they ran a second time every day against production Cloud SQL.
> Pinned by `tests/test_deploy_profiles.py`.
>
> **Backups run from the host, not from compose.** A Windows Task Scheduler
> task runs `scripts/local-backup.sh` daily at 12:30; under the cloud profile
> it hands off to `scripts/cloud-backup.sh`, which dumps all five production
> databases to `backups/<YYYY-MM-DD_HHMMSS>/`. **A backup set's age is its
> NAME, never its mtime** (`scripts/backup-sets.sh`): on 2026-11-18 a resync
> rewrote the August sets' mtimes, and the `ls -t` rotation then deleted
> thirteen November sets while keeping nine August ones. The scripts also fail
> when a run did not produce a new set (a failed dump used to verify
> yesterday's). Pinned by `tests/unit/test_backup_rotation.py`.
>
> **The proxy authenticates as a SERVICE ACCOUNT, not your ADC.** `.env` ->
> `GCLOUD_ADC_FILE` points at `credentials/sipp-runner-key.json`. The
> operator's ADC is subject to the Workspace reauth policy and expires on a
> schedule; when it does the proxy dies with `invalid_grant / invalid_rapt` and
> all five databases go unreachable. The host still looks fine at that point —
> `gcloud auth application-default print-access-token` hands back a CACHED
> token that works, while the proxy's fresh refresh is refused — so a host-side
> 200 does not clear the credential. A daemon cannot answer an interactive
> reauth challenge; re-authing fixes it for one session only. `.env` is
> gitignored and `local-deploy.sh` never rewrites this key. See
> `docs/internal/DECISIONS.md` (2026-09-01).

```bash
# Local stack (DR/dev + Local Services since the cutover)
cp .env.local.example .env.local  # fill in GEMINI_API_KEY
docker compose up -d --build
curl http://127.0.0.1:5050/health

# Test stack (postgres + dashboard only)
docker compose -f docker-compose.test.yml up -d --build
```

`scripts/local-deploy.sh` wraps the above (`build-start | start | stop | restart |
purge | open | logs | status`). It runs from a Linux shell — WSL2 Ubuntu is the
normal case — and has **no Windows half**. The nine per-module `run-*.bat`
launchers were retired 2026-08-12, finishing that migration: nothing referenced
them, and `ppa-invoicing/run-scheduled.bat` invoked
`scripts\check_oauth_token.py`, an underscored filename that does not exist. If
you are looking for how an agent runs unattended, it is `scheduler.py`, not a
batch file. The 2026-07-25 Linux-only migration
deleted `scripts/register_local_launcher.py`, `scripts/local_launcher.py` and the
`:5051` mini-dashboard, but the script kept calling them, so every deploy printed a
`mydash://` registration warning and `purge` swallowed a missing-file error. There
is one dashboard, on `:5050`; `local-deploy.sh open` is the launcher and goes
through `core/browser.py`, which launches in a daemon thread because on WSL
`webbrowser.open()` blocks until the Windows browser exits. Don't reintroduce a
protocol handler, a `reg.exe` call, or a `/mnt/j` check.

## Local Services — the agent that needs your desktop

`bank_downloader` is marked `cloud_run: false` in `office-config.json` because
it needs a **local interactive runtime**, not because it is optional. It is
grouped under **Local Services** in the dashboard status matrix; don't scatter
it back into the business categories (`tests/unit/test_agent_run_configs.py`
guards the grouping against `cloud_run`).

**`cash_management` left this group on 2026-12-02.** Its one local need was
the SunWest balance scrape, which now runs headless with the stored PIN and
reads the emailed login code from the mailbox (below), so it is the Cloud Run
job `sipp-cash-management` — 25th at 08:20 (08:00 can share a minute with the
Monday/Tuesday 08:00 jobs), 2Gi for Chromium — grouped under **Payables &
Cash**. A SunWest page change now fails in the cloud, unattended: the
diagnostics land in the job's own disk, so read the run's stdout first. `bess_sizing` is also `cloud_run: false` but only because it is
an on-demand calculator — it needs nothing local and stays in Capital Finance.

**`file_renamer` left this group on 2026-09-09 — a flag that outlived its
reason.** It was Windows-only when it scanned `J:\Invoices\Inbox`; the
2026-07-25 Linux migration moved it onto Google Drive (`storage.json` →
`paths.renamer_staging`) and it has needed nothing local since — no browser, no
stdin, no display, just pdfplumber → Tesseract → Gemini vision over a Drive
folder. Nobody flipped the flag, so it stayed excluded from the derived Cloud
Run joblist and its dashboard Launch button answered

> `no Cloud Run job for 'file_renamer': it is marked cloud_run=false (a Local
> Service needing an interactive desktop), so it runs locally and cannot be
> triggered in the cloud`

— a correct message about a classification that had been wrong for six weeks.
It is now `cloud_run: true`, job `sipp-file-renamer`, on-demand (no Cloud
Scheduler trigger, since `schedule` is null), grouped under **Platform**.

The reason it stayed wrong is that **nothing connected the flag to the thing it
described**. The agent stopped touching local disk in one commit; the flag
saying it needed local disk lived in another file and was never re-derived. The
three joblist tests each asserted `"file_renamer" not in keys` with the comment
`# headed Chromium — needs a human + display` copied down from
`bank_downloader`, so all three passed on both sides of the migration while
pinning a claim that had become false.

**The OCR binaries are a second instance of the same shape.** `pytesseract` and
`pdf2image` are wrappers that shell out to `tesseract` and poppler's
`pdftoppm`; the wheels import cleanly on an image carrying neither, so
`rename-workflow.py`'s `try: import pytesseract / except ImportError: HAS_OCR =
False` degradation guard **cannot see a missing binary** — the import succeeds
and the call raises. `pytesseract` had been commented out of
`requirements.txt` since the image never needed it. Both are now active
requirements and the Dockerfile's `agents` stage installs `tesseract-ocr`,
`tesseract-ocr-eng` and `poppler-utils`. `tests/unit/test_ocr_binaries_in_image.py`
derives the pairing from the `cloud_run` flag and checks it in both directions —
a wrapper with no apt package, and an apt package no consumer imports.

The install is on the `agents` stage, which `local-scheduler` and
`local-dashboard` both derive from, so every image that ever *executes* an agent
has it; the cloud `dashboard` service only triggers jobs and is deliberately
left without.

`bank_downloader` drives a **headed** Chromium so a human can complete bank MFA;
`--dry-run` still opens the browser and skips only the file writes, and
`--no-email` is accepted but ignored (the summary email always sends).

**"Is a human here?" is not "is there a stdin?"** The Launch button runs the
agent with no stdin while a person is at the desktop watching the browser
window, so `download-statements.py::_unattended()` reads `SIPP_UNATTENDED`
(set by `scheduler.py` on its own subprocesses) and falls back to "is there a
display", never to `stdin.isatty()`. Unattended, the four manual-login waits are
**skipped** rather than shortened — Playwright reads `timeout=0` as *wait
forever*. A bank flagged `manual_only` in `bank-config.json` is skipped with a
named reason on an unattended run and still attempted when someone is there.
`manual_steps` hands a named automated step (Bluevine `year`, NBKC `nav`) to the
human at the browser instead of trying it and reporting a failure.
`tests/unit/test_bank_manual_only.py` pins all of it.

**SunWest's emailed login code is read from the mailbox, never cached**
(2026-12-02, `core/bank_otp.py`). Since 2026-11 SunWest emails a login code
("Out of Band Authorization - One Time Passcode", "Your one-time passcode is
NNNNNN") whenever it sees an UNREGISTERED device. The first live run filtered on
the device-registration subject ("User Verification") and waited out the real
code, so the mail is matched on the SENDER alone — and both SunWest logins
(`download-statements.py`, `fetch-sunwest-balances.py`) started a fresh
Chromium every run, so every run was a new device. Both now open the shared
persistent profile `modules/bank-downloader/.browser-profiles/sunwest`
(bind-mounted, git- and docker-ignored: it holds session cookies) and tick
"remember this device"; when the challenge still appears, the login reads the
code from the mailbox named by `bank-config.json -> banks.bank_1.otp_email`
(`mail_purpose`, default `bank`). Only a message that arrived AFTER the
password was submitted is used — the matching ids are snapshotted first — and
the code is read from the "code is NNNNNN" phrase, because the body also holds
font-URL version numbers and the report date. **A code is never typed into
a logged-in page:** in that run the login finished mid-wait and the page became
the dashboard (Quick Transfer, Stop Check), so the wait stops when the login
completes, the field is re-checked right before typing, and comboboxes,
read-only and decimal fields are never candidates.

**The page after the User ID asks for the PIN, never the password.** It has one
field labelled "PIN"; the account password is never asked at login and differs
from it (operator, 2026-12-02). `encrypt-sunwest-creds.py` therefore stores
`pin` (prompted twice, length printed — a mistyped secret was stored as 6 of
16 characters) and `bank_otp.sunwest_pin()` is the one reader (a pre-rename
file's `password` is what was always typed into that box). Once the PIN is
taken the field goes `disabled` and a SECOND field, "Enter Your One-Time
Passcode", appears with a Login button — that is where the emailed code goes,
so "pin" is never a code-field label. A wrong PIN is refused SILENTLY: Continue
does nothing and no code is mailed. `confirm_password_submitted` waits for the
page to move, presses Enter once if it has not, and never resubmits after a
visible refusal (each submit is a login attempt). The fields carry random ids
that change on re-render, so the code field is looked up afresh after the mail
wait. Nothing OTP-related is cached.

**After login, two things about the Angular site (2026-12-02).** Its bulletin
banner ("Holiday Processing Hours") covers the forms and intercepted EVERY
click — all six November statements fell back to "download manually" — so both
scripts call `bank_otp.hide_sunwest_bulletins(page)` (an init script, so it
survives navigation). And balances live at `/smallbusiness/app/accounts`
(the old `/accounts` redirects to the dashboard) behind an ng-select
`#selectAccount`; `fetch-sunwest-balances.py` opens it by mousedown/keyboard,
never a pointer click, and keeps a balance only when `h2.panel-title` shows
the account it asked for. Pinned by `tests/e2e/test_sunwest_account_picker_browser.py`.
A failure saves the page as
`sunwest-otp-<status>` / `sunwest-login` in the diagnostics directory. Pinned by
`tests/unit/test_bank_sunwest_email_otp.py` and
`tests/e2e/test_bank_email_otp_browser.py`.

**The Launch button runs agents as subprocesses of the dashboard container**, so
that container needs the host's X socket. Two bugs made this look like "local
services don't launch":

1. `run-monthly.py` called `logging.get_logger(...)` — stdlib `logging` has no
   such name — so every `bank_downloader` run died with `AttributeError` on the
   first line of `main()`. It is structlog.
2. The X11 mount existed on `scheduler` but not `dashboard`, and on the Docker
   Desktop of 2026-08 it pointed at nothing anyway: that Desktop ran the daemon
   in its own VM, so a literal `/tmp/.X11-unix` resolved to *that VM's* empty
   directory and the socket had to be reached over the WSL share
   (`\\wsl.localhost\<distro>\tmp\.X11-unix`).

**That share form is now wrong.** Docker Desktop 29.8 / Compose 5.5 (fresh
install, 2026-09-15) REJECTS it as a bind source — `includes invalid characters
for a local volume name` — and plain distro paths bind-mount correctly from a
WSL shell (the X0 socket and the ADC key file were both read back inside a
container). `scripts/local-deploy.sh` therefore writes `X11_SOCKET_DIR=/tmp/.X11-unix`
on every host, and `.env -> GCLOUD_ADC_FILE` (which the script never rewrites)
must be a plain `/home/...` path too. A leftover UNC value in `.env` fails the
`cloudsql-proxy` container at create time, before anything else starts.

`scripts/local-deploy.sh` writes `X11_SOCKET_DIR` and `DISPLAY` into `.env`
(gitignored, read by compose interpolation), so both `local-deploy.sh start`
and a bare `docker compose up -d` get a working display. On WSL2 the browser
window appears on the Windows desktop through WSLg.

---

## Incident Origins (O&M)

`incident_tracker` is the single lifecycle engine — dispatch → quote → approval →
closeout → invoice reconciliation. An `origin` column distinguishes where a ticket
came from, so non-telemetry work reuses that machinery instead of duplicating it:

| origin | Raised by | Priority from |
|---|---|---|
| `alsoenergy` (default) | `1-parse-alsoEnergy.py` | economic dispatch (kW × CF × PPA) |
| `vendor_email` | `6-vendor-reports.py` | Gemini severity |
| `pm_scheduled` | `run_pm_scheduler.py` | schedule due date |

Site-level tickets use sentinels (`ae_inverter_name='SITE'`, `device_type='Site'`)
and carry `work_category`, which maps to `vendor_contacts.specialty` for routing.

**Non-generation work has no revenue at risk.** `2-triage.py` excludes
`vendor_email` and `pm_scheduled` from the revenue refresh — a wasp nest with a
computed $0 revenue-at-risk would otherwise look like a resolved fault.

**One open visit per (site, vendor)** (`_visit_key` in `3-dispatch.py`). Vendors
are resolved first, then tickets group by `(site_id, vendor_id)`, whatever their
fault text, detection day or location within the site. `site_id` is the LLC, so
Fairhaven's Civic Annex and Well House share a visit, and each item names its own
location and fault in the email. A ticket raised while that vendor already has
an open visit at the site (`DISPATCHED` / `VENDOR_CONFIRMED` / `PARTS_PENDING`)
becomes a `visit_addon_draft` naming the open tickets, not a second truck roll.
Escalations go out one per visit. Vendor-report intake merges a repeat report
into the open ticket for the same `(site_id, work_category)`.

It replaced a `(site, fault_type, day)` key that only grouped tickets dispatched
in the same run with the same fault string on the same day. Measured
2026-10-01: Pine Hollow 2.7 and 2.8 (same vendor, same run, same symptom) went
out as two drafts; six Vegetation/Pest tickets got six dispatch drafts and six
escalations. Pinned by `tests/integration/test_om_visit_dispatch.py`.

An add-on is a **new message**, not a reply on the open thread: neither
`create_draft` nor `send_external` takes a thread parameter. Whether vendor mail
is SENT or DRAFTED is config (`outbound_email.delivery.om_vendor`, see *Outbound
Mail* below).

**The dispatch reviewer judges; it never decides.** `dispatch_review.py` asks
the LLM to check each visit before its draft is created (vendor trade vs. the
work, grouping, duplicates) against the vendors assigned to the site. A flag is
printed as `[DISPATCH REVIEW] FLAGGED`, written to `dispatch_log`
(`action='review_flag'`) and the ticket notes, and leads the daily dispatch
status email. It never changes the vendor, grouping or content, and a failed
review is "unavailable", never a pass and never a block. Its one effect under
automatic sending: a FLAGGED visit is held as a draft for a human
(`3-dispatch._om_vendor_how`) instead of being sent.
`tests/unit/test_dispatch_review.py` fails the build if the reviewer gains a DB
or mail call, or if dispatch reads its `suggested_vendor`.

**A thread id is never cleared while its draft is unsent.** Recovery used to
set `gmail_thread_id = NULL` when a dispatch draft had not been sent yet, and
nothing retried after that, so grouped tickets lost their thread for good.
Recovery now updates every ticket that shared the stale id
(`core/gmail_thread_ids.py::record_recovered_thread`), and the thread monitor
re-links open tickets whose id is NULL.

**An escalation to HIGH_PRIORITY re-enters dispatch.** Dispatch Action 1 selects
`status='MONITORING'` only, and `BATCH_QUEUE` is where timed-out BATCH tickets
wait for a human. `enrich_incident(priority='HIGH_PRIORITY')` therefore also
moves a `BATCH_QUEUE` ticket back to `MONITORING`, and an "underperforming" CF
reading never downgrades an open HIGH_PRIORITY ticket. Until 2026-10-01 a ticket
that went non-working after timing out sat HIGH_PRIORITY-in-BATCH_QUEUE forever:
no vendor draft for 18 days, every run green. Pinned by
`tests/integration/test_om_escalation_reentry.py`.

**Vendor-report intake pages the whole window and classifies each message
once** (`om_scan_log.source_type='vendor_report'`). It read one page of 50 and
re-sent the same 50 to the LLM every day. A failed classification is not a
verdict and is retried.

**`SITE_NAMES` is mutated in place, never rebound.** `cf_report_lib` imports
the dict by name; the old rebind left the CF feed on the open-source placeholder
names ("Entity7") on every Cloud Run execution since the W5 cutover, because
only a local machine has the gitignored name cache that hid it.

**A dead site is not a weather transient.** Triage Check 5 (A3 correlation,
`core/monitoring/correlation.py::classify_site_drop`) suppresses a uniform
multi-inverter drop as weather/grid so a cloudy day does not roll a truck. It
had no notion of *how far* or *how long*: NVSD Hartley Westbrook produced
0 kWh on all four inverters from 2026-10-26, the CF feed raised the tickets to
HIGH_PRIORITY every morning, Check 5 demoted them to BATCH as "100% dropped
100% uniformly — likely weather" before dispatch ran, and the site went 14
days with no vendor draft and thirteen identical notes per ticket. Two rules
now beat suppression, in order: a **majority of the site's inverters at or
below `non_working_cf_pct_max`** is `site_outage` on the day it is seen —
catastrophic, immediate truck roll, no confirmation window — and a uniform
partial drop persisting past `confirmation_days` is `site_outage` too. Check 5
raises either to HIGH_PRIORITY with `full_site_outage=1` so Action 1 picks it
up. The drop% it computes against a trailing site average is untrustworthy on
a dead site (measured −600%); the dead-site rule reads the inverters' own CF.
Pinned by `tests/unit/test_correlation_site_outage.py`, which drives the real
`run_correlation_check` against production-shaped rows.

**Vendor correspondence is ticket evidence; the pipeline used to throw it
away.** `7-vendor-correspondence.py` (after intake, before triage) reads mail
FROM known dispatch vendors through the mail provider and asks which OPEN
ticket each message proves something about — a service report, completion,
invoice, payment or scheduling note. Each match is an `incident_evidence` row
(the idempotency key and what a human sees next to Close), links the real
thread to a ticket that has none, and a service report or completion sets
`vendor_confirmed=1`. Triage Check 4 then moves a confirmed `vendor_email` /
`pm_scheduled` ticket to **PENDING_CLOSEOUT, never CLOSED**: a SITE ticket
can never get `ae_normal_at`, so without this rule it was reachable only by
the console's Close button, and PENDING_CLOSEOUT keeps intake's
one-open-ticket-per-(site, trade) merge active so a late reply lands on the
ticket instead of opening a new one. A completed PM ticket completes its work
order. Vendor invoices get the AP intake label (ap-config
`gmail.source_label`) so `step1_fetch` files them — vendors billing through an
internal Google Group (`'Acme Pest' via Operations <operations@…>`) never
reached AP, because intake excludes the internal domain and the group never
carried the label. Vendor identity: exact address, then domain suffix
(`svc-mailer.acmepest.example` is Acme Pest) except on consumer
domains, then the relay's quoted original name. Measured 2026-11-09: Pine
Hollow's wasp remediation was performed (08-04, 08-11), invoiced (#2500417) and
paid (09-03) in the operator's own threads while nine tickets sat DISPATCHED
with "no vendor reply" — the thread monitor follows only the platform's own
drafts, and intake had classified 627 of 627 vendor messages as "not a site
issue". Pinned by `tests/unit/test_vendor_correspondence.py`, whose fixtures
are the real messages.

## Preventive Maintenance

`pm_templates` → `pm_work_orders` → ticket → dispatch. `applies_to` scopes a
template (`''`/`all`, `region:CA`, or a comma-separated `project_co` list) — it
was previously read but never applied, so every template fanned out to every site.
`pm_schedule` is the human-facing plan (cadence, vendor, `next_due`).

## QBO Class Mapping

QuickBooks Class names drift from legal entity names. `fetch-qbo-costs.py` maps
them at ingest via `entities.json` → `invoice_name_aliases`; unrecognized classes
go to Gemini, which returns match / create / allocate, and the verdict is recorded
in `qbo_class_aliases` so each class is classified once. Parent-company and
unclassified bookings allocate across SPVs by kW share, preserving `qbo_txn_id` on
every allocated row — dedup keys on `(qbo_txn_id, project_co)`, and losing that id
silently double-counts.

## PPA Uptime Thresholds — 98% and 10% Are Different Questions

`modules/ppa-invoicing/scripts/2-process-uptime-report.py` applies two thresholds.
They look redundant and are not; neither is a tunable knob for the other.

| Threshold | Scope | Flag | Means |
|---|---|---|---|
| `DEFAULT_UPTIME_THRESHOLD = 98.0` | **monthly average** per site | `⚠ BELOW THRESHOLD` | O&M performance signal — the site underperformed for the month. |
| `BILLING_ISSUE_THRESHOLD = 10.0` | **any single day** | `🚨 BILLING ISSUE` | **Check this site's PPA billing before invoicing.** A day at <10% uptime means the site was effectively down, so the metered energy for that month may not be what the PPA should bill. |

The 10% flag is deliberately a *notification*, not an automatic adjustment: it
routes a site to the human for a PPA-billing check and lands on the dedicated
`🚨 Billing Issues` sheet with the specific dates. Nothing downstream of it
writes `billing_adjustments` or alters an invoice — same rule as the curtailment
tracker below. Do not "reconcile" the two numbers, raise 10% toward 98%, or wire
the flag into invoice generation.

**The 10% flag must reach the summary a human reads.** It used to stop in step
2's log and workbook: the pipeline summary and status email are built from step
3's invoice-PDF checks, so October 2026 reported "Billing flags: 0 (none)" and
"Billing Checks Passed" with one site at 0% for six days. `core/ppa_uptime_flags.py`
reads step 2's metadata sidecar into step 3's console summary and the status
email (body and subject); a missing sidecar is "not checked", never a pass.
Pinned by `tests/unit/test_ppa_uptime_flag_reaches_the_summary.py`.

## Outbound Mail — Sent Automatically Since 2026-12-08

The tenant moved O&M ticket mail and PPA invoices from reviewed drafts to
automatic sending ("we have run for many months and confidence is high").
`core/outbound_mail.py` reads `company-profile.json -> outbound_email`:

| Key | Meaning |
|---|---|
| `from_name` / `from_email` | From header on every vendor/offtaker draft AND send. Must be the mailbox or a **verified send-as alias** of it — Gmail silently rewrites an unverified From. (Acme: `operations@` is an accepted alias of the delegated mailbox, checked 2026-12-08 via `users.settings.sendAs.list`.) |
| `signature` | Appended once to every vendor/offtaker body. Gmail does NOT add an alias signature to API mail, so the platform writes it. PPA's `body_template` uses `{signature}`. |
| `delivery.om_vendor` | dispatch, visit add-on, escalation, redispatch, CF close-out |
| `delivery.om_admin_notice` | quote-approval / completion notices TO THE ADMIN (`send` → internal mail). The quote itself is still approved by a person. |
| `delivery.ppa_invoice` | the monthly PPA invoice to each offtaker |

**A From always carries the same Reply-To** (both providers' builders,
2026-12-08). A reply from the mailbox that OWNS the From alias is treated by
Gmail as a reply to its own sent mail and went to the original recipients —
the operator's reply to an operations@ message was addressed to their personal
address. Pinned by `tests/unit/test_mail_reply_to.py`.

`"send"` sends; anything else (or a missing key) drafts. A placeholder
(`CHANGE_ME`) is unset — never a From, never a signature. **To revert a flow,
set it to `"draft"` in `config/local/company-profile.json` and redeploy** (it is
baked into the image).

**What the platform doubts is still a draft, even under `send`:**

- an O&M visit the dispatch reviewer FLAGGED;
- a PPA invoice with a PDF-check flag, a 10%-uptime billing issue on any of
  its sites, no uptime row for that LLC, or an unreadable step-2 sidecar
  (`3-download-and-send-invoices.send_hold_reason`). These checks used to be
  read by the human reviewing the draft; with no human, the check keeps it one.
  The status email lists them under *Held for Review* and its subject says
  `HELD FOR REVIEW`.

**A send is recorded intent-first, like a draft — and resolved from Sent mail.**
`core/db_items.deliver_once(how="draft"|"send"|"notify")` (`create_draft_once`
is its draft form) commits `send_pending`, sends, then marks `sent` with the
real thread id. A provider error leaves `send_pending`, because a timeout can
follow an accepted send; the next attempt searches Sent by exact subject —
found → adopted, absent → `send_failed` and sent again, search error →
`DraftPendingError`. Never mark a send failed on a guess, and never retry one
blind: a vendor emailed twice is the failure this exists to prevent. PPA
invoices get the same guarantee from `draft_disposition` (Sent by exact
subject) before anything is sent. A sent dispatch stores the REAL thread id, so
`_live_thread_state` sees a live thread and no draft-id recovery is needed.

Readers asking "was this ticket mailed?" use `db_items.DELIVERED_STATUSES`
(`draft_created`, `sent`), never `= 'draft_created'`.

**Internal reports go to `notification_email`, never to `admin_email` as such.**
`admin_email` is an IDENTITY (the delegated-mailbox fallback); `notification_email`
is a DESTINATION and may be a shared group. Acme points it (and ap-config
`summary_to`, llc-email-config `notification_email`, office-config
`notifications.email`) at the operations@ group, so quote-approval notices reach
either operator, and either approves by replying on the vendor thread (which
also lands at operations@). Senders resolve it with
`core/mail_recipients.internal_report_to()`; the greeting is
`internal_report_greeting()` (`notification_name`). Five senders had hard-wired
`admin_email` as the recipient, and the case agent's quote-approval read an
`om-config.admin_email` no tenant had, so approving it always raised. Internal
mail is still FROM the delegated mailbox and still `SIPP - ` prefixed.

**Not changed:** the O&M case agent and the orchestrator still propose only and
have no send path (`test_om_agent_no_send.py`); internal reports still use
`send_message`. Unit tests pin the template (all `draft`) through an autouse
fixture in `tests/unit/conftest.py`; a sending test asks for the `outbound`
fixture. Pinned by `tests/unit/test_outbound_auto_send.py`.

## Performance KPIs — One Writer

`performance_kpi_daily` is written **only** by `scripts/populate_performance_kpi.py`
(`scheduler.py` runs it; `infra/gcp/__main__.py` schedules it as `sipp-kpi-compute`).
A second implementation, `core/monitoring/kpi_populator.py`, selected
`site_id`/`actual_kwh`/`expected_kwh` from `cf_daily_summary` — none of which are
columns on that table — so every call raised, a blanket `except` swallowed it, and
it returned `[]`. Six tests "covering" it passed against that empty list. Deleted
2026-08-02; `tests/test_kpi_populator.py` now seeds a synthetic site and asserts
real numbers against the production path. Extend the script; don't add a second writer.

`availability_pct` there is measured uptime from `site_uptime_daily`, NULL when no
report covers the site-day. Never derive it from actual/expected — that is
`performance_ratio`, and computing it that way reported 100% during real outages.

## The Run Popup Is a Viewer, Not the Run

`_stream_local()` in `dashboard/app.py` owns the agent subprocess in a
**background thread**; the SSE generator only tails its output. Closing the run
popup, clicking beside it, or reloading the page cancels the HTTP stream — it
does not stop the agent, and `finish_run` + the supervisor review still record
the real result.

It used to run the subprocess inline in the generator and `proc.kill()` on
`GeneratorExit`, so a stray backdrop click SIGKILLed the agent and stamped the
run `rc=-1 / "client disconnected" / HIGH risk`. Run #943 died that way 95s into
an AR reconciliation, *after* Step 1 had written five July-2026 invoices — the
worst moment to stop, since an agent halfway through its writes leaves partial
state behind. Don't reintroduce a kill-on-disconnect path;
`tests/unit/test_run_streaming.py` pins the behaviour.

## The CSRF Token Expires; the Page Renews It

`_enforce_csrf` (`dashboard/app.py`) validates `X-CSRFToken` on every
cookie-session POST/PUT/PATCH/DELETE, and `WTF_CSRF_TIME_LIMIT` is **one hour**
— a SOC2 CC6.6 control, kept on purpose. The page reads its token once from
`<meta name="csrf-token">`, and the dashboard is a single page left open for
hours, so every click more than an hour after load failed with
`CSRF validation failed — reload the page and retry` (2026-10-14: page loaded
16:04Z, Approve on an AP invoice at 19:22Z, three 400s; every POST from the
same tab in its first 15 minutes was a 200).

The `window.fetch` wrapper in `dashboard.html` now answers that **exact**
rejection by fetching `GET /api/auth/csrf-token` (auth-gated, GET-only) and
retrying the request **once**, keeping the new token. The rejection is raised
in a `before_request` hook before any route runs, so the retry cannot double an
action. Ordinary 400s are not retried, and a second rejection is returned as-is.
The client keys on the message prefix `CSRF validation failed`;
`tests/unit/test_csrf_token_refresh.py` fails if the two drift, and
`tests/e2e/test_csrf_refresh_browser.py` pins the behaviour in Chromium.
**Don't fix a stale-token report by raising or removing the time limit.**

## Reserves — Config, Not a Prompt

`config/reserves.json` declares each pooled reserve account: a `requirement`
(`months_of_rent` | `fixed` | `dscr_multiple`), a list of `deductions` already
committed against the balance, and an `allocation` (`pro_rata` by a basis |
`equal` | `by_target`). `core/finance/reserves.py` evaluates it; a new tenant is
a config entry, a new rule shape is one function in a registry.

**Deliberately not an LLM prompt.** These numbers feed lender covenant
reporting, so they must be reproducible and inspectable. Same rule as the QBO
class mapper: an LLM may classify a name, but arithmetic on money is code.

**Shortfall is aggregate, never per-component.** `run_reserve_manager.py` used
to compare one pooled balance against each lease target individually — Maplewood's
leases need $188,400 between them and the largest single target is
$37,900, so every lease passed while the entity was six figures short. A pooled
shortfall was structurally undetectable.

**An unreadable balance is UNKNOWN, not funded.** Plaid needs
`account.account_ref`; without it the manager reports the reserve as
unassessable rather than guessing. It previously took whichever access token
answered first, stamping one unrelated balance onto every reserve.

`sync_finance_terms.py` derives `target_balance` from the requirement rule and
never writes `current_balance` (a measurement the manager owns). It reports
reserves the spec no longer names rather than deleting them — they carry
`reserve_balances` history, and a rename is indistinguishable from a retirement.

## Not Every Entity Is a Project Company

`site_registry.entity_type` mirrors `entities.json` `type`. `'spv'` is a project
company LLC; any other type (an entity owned outright, with no debt and no PPA) is a
legitimate entity but not one. "Project company LLCs" means
`WHERE entity_type = 'spv'` — `core/data_analyst.py`'s SCHEMA_CONTEXT says so.
Without it, "the project company LLCs" returned one row too many and the answering
model dropped a real LLC at random to fit the count it expected.

## Portfolio Access Is Default-Deny

A deployment can hold portfolios that belong to different owners, so a role
granted on ONE portfolio opens only routes that narrow themselves to it.
`core/auth.py::require_role(*roles, access=...)` says what a portfolio grant is
worth on a route:

| `access=` | Who passes | The route body must |
|---|---|---|
| `ACCESS_GLOBAL` (default) | a role held GLOBALLY | nothing: it is tenant-wide, and closed to portfolio users |
| `ACCESS_PORTFOLIO` | a global role, or the role on a portfolio | apply a `dashboard/scope.py` helper to every read and write |
| `ACCESS_SELF` | any holder of the role | touch only the caller's own records |

- **A role held globally is that role on every portfolio that is not
  restricted** (`portfolios_in_scope`). It used to pass the unscoped routes and see NOTHING
  on the scoped ones, because the filter asked only for portfolio grants.
- **Scope follows the route's roles, not "any grant".** Analyst on one
  portfolio and finance on another is finance on one.
- **An object is checked, not just a list filtered.** A ticket, proposal or
  chat action belongs to its site's portfolio (`_incident_in_scope`); out of
  scope answers the same 404 as unknown, and the check comes BEFORE the row is
  claimed. A ticket with no site is the HOME portfolio's (below). Rejecting is
  a decision on the target too (`policy.targets_in_scope`).
- **An agent run covers every portfolio**, so launching one (`/api/execute`,
  AP fetch, the chat's `run_agent`) needs a global admin until runs are per
  portfolio. "Dispatch this ticket" dispatches the named tickets only
  (`dispatch_high_priority(only_ids=...)`); it used to run the whole queue.
- **The chat analyst is default-deny too.** A table with no owner key is empty
  for a scoped session unless listed in `data_analyst._SHARED_TABLES`; run
  logs, debt and lease schedules and reserve balances used to pass through
  whole.

### A restricted portfolio, and the home portfolio

One deployment can hold a portfolio with a different owner from the rest. In `portfolios.json`:

- **`"access": "restricted"`** on a portfolio: only a role granted ON it
  reaches it. A global role, a platform admin and the API key do not
  (`core.auth.global_scope`), and naming it in `?portfolio=` is a 403 for
  them. "Full data access" therefore means "entitled to every portfolio", not
  "is an admin". Only that portfolio's own admin can change who is on it
  (`admin._restricted_admin_portfolios`); the first grant is made in the
  database by the operator.
- **`home_portfolio`** (default: the only unrestricted portfolio): the owner of
  whatever no entity owns: the shared mailbox, a bill naming no LLC or a
  company that is not ours, a ticket with no site, a run log. Whoever holds
  the home portfolio keeps those; a user granted only another portfolio does
  not. A NAME is called unregistered only when the registry was read
  (`scope._is_unowned` fails closed).

Everyone who is not on the restricted portfolio keeps the deployment minus
it, which is why a scope is an `LlcScope` (`core/portfolio.py`), not a bare
set: it carries `unowned` (home portfolio held) and `excluded` (the left-out
entities). `is_complement_scope` is "everything except": the chat analyst
drops rows by the EXCLUDED keys (`data_analyst._drop_excluded_rows`), the
orchestrator searches the mailbox, and AE Live keeps PowerTrack when no
left-out entity is on that account, but never the raw `sipp_db` server.
A plain include-set would have emptied every key-less table and taken the
mailbox and PowerTrack away from the operator the day a portfolio was marked.

Text with no owner column is screened by NAME
(`core.portfolio.identifying_terms`: entity names and aliases, sites, storage
assets, a portfolio's names, a provider only they use): run logs through
`scope._redact_run` on every route that returns one, mail hits in the
orchestrator, RAG incidents in the AE prompt. **It is a screen, not a
guarantee**: a line that describes the entity without naming it stays, and a
run still covers every portfolio. Reports mailed to the shared recipients
leave the restricted entities out (`for_shared_audience`; the weekly O&M
workbook). `tests/conftest.py` strips both keys so no tenant's settings decide
a test; `tests/unit/test_restricted_portfolios.py` pins the model.

Until 2026-12-14 34 of 146 routes filtered by portfolio and the rest accepted a
portfolio grant anyway (`has_role` with no portfolio unions every grant): admin
on one portfolio could approve an O&M agent proposal on another's ticket.
`tests/unit/test_route_portfolio_access.py` sweeps every route with a user who
holds every role on one portfolio, and fails when an `ACCESS_PORTFOLIO` route
applies no scope helper. Still tenant-wide and therefore global-only: AP, run
logs, most finance writes, and every agent run (`docs/internal/OPEN_WORK.md`).

## Stale Images — Check This Before Debugging Any Container Failure

**A container failure may be old code, not a live bug.** Only `modules/` and
`config/` are bind-mounted; `core/`, `dashboard/`, `scheduler.py` and
`office_manager.py` are baked into the image. A container left running across a
fix keeps serving the version it was built from. Curtailment run #902 failed on
a `UniqueViolation` **three minutes after** the `ON CONFLICT` fix was committed
— the fix was in the repo, the image predated it, and nothing in the traceback
said so.

**First move when a containerised agent fails: check provenance, not the code.**

```bash
curl -s http://127.0.0.1:5050/health | python3 -m json.tool   # .build.stale
```

`stale: true` means the image predates HEAD — rebuild and re-run before
investigating anything else. It is true only when both SHAs are known and
differ, so `false` never means "I couldn't tell". Inside a container
`working_tree_sha` is `unknown` (no `.git`), which is correct: only a host-side
caller can judge staleness.

Every run also records `runs.code_version` (`<sha>[-dirty]@<build_time>`), so a
past failure carries the image that produced it — no archaeology needed.

**A matching SHA does not mean matching code.** With uncommitted changes the
SHA is unchanged while the source is not, so `image_is_stale()` compared
`a3de739` to `a3de739` and reported "current" for a container built before the
edit. `core/` is baked but `modules/` is bind-mounted, so a bind-mounted script
importing a brand-new `core/` module fails with `ModuleNotFoundError` while the
image still claims to be at HEAD — O&M run #1025 died on
`No module named 'core.email_subject'` with `start` reporting nothing stale.
The check now treats a dirty working tree (or an image built from one) as
unverifiable and rebuilds.

**Rebuild every service that bakes `core/`, not just the one you noticed.**
`dashboard` and `scheduler` both do. Rebuilding only the dashboard is what left
the scheduler importing a module that did not exist in its image.

**`scripts/local-deploy.sh start` corrects this automatically**: it compares
each running container's provenance to the working tree and rebuilds before
starting. Prefer it over a bare `docker compose up -d`, which will happily start
stale images.
`local-deploy.sh` writes `GIT_SHA`/`GIT_DIRTY`/`BUILD_TIME` into `.env`, which
compose passes as build args — build by hand and provenance is `unknown`.

## Container TLS Trusts certifi, Not the Base Image

`SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` point at certifi (symlinked to
`/etc/ssl/certifi-cacert.pem`, stable across a `PYTHON_VERSION` bump). The slim
image's `ca-certificates` ages with the base tag: CAISO OASIS serves a valid
Sectigo chain that the WSL host accepts and the container rejected as
`self-signed certificate in certificate chain`, because the chain ends at a root
Debian has since distrusted.

Diagnosis that settles this class of failure — compare host and container:
the certificates were **byte-identical** (same SHA-256), so it was neither TLS
interception nor a CAISO problem, only the trust store. certifi was already in
the image via pip and validated it correctly; it just was not what OpenSSL
consulted. pip keeps certifi current, so it does not re-rot as the base tag ages.

This affected **every outbound HTTPS call from the containers**, not just CAISO —
it went unnoticed because Gemini, Plaid and Google chain to roots the stale
bundle still trusted.

## Covenant Extraction — Propose, Never Apply

`scripts/extract_covenants.py` reads lease and loan PDFs with Gemini's **native
document understanding** (the PDF goes whole to `call_gemini_with_documents` —
OCR, layout, tables and page structure in one pass, so a scanned execution and a
born-digital one take the same path). It extracts any coverage ratio — DSCR,
fixed-charge, rent coverage, debt yield, interest coverage, LTV — which all
share one shape: ratio, operator, threshold, test frequency.

**It writes nothing.** Every finding carries the page number and a verbatim
quote, and a human copies accepted covenants into `debt.json` / `leases.json`
before `sync_finance_terms.py` loads them. A covenant threshold decides whether
an entity is reported in breach to a lender; an extracted number that is quietly
wrong recreates exactly the false comfort of `min=0.00` passing every DSCR.
`tests/unit/test_covenant_extractor.py` fails the build if the script ever grows
an INSERT or a DB connection.

The prompt forbids inferring a market-standard value, requires an empty list
when a document imposes no covenant, and separates a cash-trap **trigger**
(diverts cash) from a **covenant** (breach is a default) — verified against a
document containing both, where it correctly reported only the covenant.

Same principle as reserves: an LLM may author a spec for a human to approve; it
does not evaluate one at run time.

## Covenants Attach to an Entity, Not Only an Instrument

`covenants.instrument_id` was `NOT NULL REFERENCES debt_instruments(id)`, so a
covenant could exist only where a debt instrument did. An SPV that is
**sale-leaseback financed** has no instrument at all — its covenants had
nowhere to live, `covenant_min` fell back to `0.00`, and every DSCR passed.
`project_co` is now an alternative owner (CHECK: one of the two must be set),
loaded from `leases.json` `covenants[]` by `sync_lease_covenants`, and the
monitor reads both paths.

`rent_coverage` maps to the `dscr` metric on purpose: for a leaseback SPV the
debt service **is** the lease rent, so a "Lease Coverage Ratio" is measured
against the denominator the monitor already computes. Left unmapped it would sit
in config under a metric the engine never evaluates — configured and still never
checked, which is the failure this whole area keeps producing.

Thresholds came from the executed documents via `scripts/extract_covenants.py`
and each carries its `source_document` (file + page) and its test frequency. A
monthly reading below a threshold tested less often is indicative, not a breach.

## AP Intake — the Biller Decides AR vs AP, Not the Email Sender

`step1_fetch.py` must reject our own **outgoing** PPA invoices (AR) while accepting
vendor bills (AP). The rule keyed off the *email sender domain*: anything from the
tenant domain was "OUTGOING (AR) — never invoice". That is wrong for the normal way
a human injects a bill — **forwarding it into the AP mailbox from their own
address**. Gemini applied the rule faithfully and said so in its own reason:
*"This document is an invoice from an external vendor, likely forwarded internally,
so 'other' is appropriate."* A genuine Panel Polishers invoice went to `_Review`
and never became an AP invoice.

The prompt now decides from the **biller printed on the document** (letterhead /
"Remit to"), and states explicitly that an internal email sender does not make the
attachment ours. AR protection is unchanged and still verified: outbound PPA
invoices are rejected because the biller is a portfolio LLC, which is the real
reason — not the envelope.

**A message leaves the intake queue only when it gets the Completed label.** That
makes the query `label:<src> -label:<src>/Completed` load-bearing, and two bugs let
mail sit in it forever, unprocessed and invisible:

| Bug | Effect |
|---|---|
| `messages.list` called once with no `nextPageToken` | Only the newest page was ever seen; older mail was starved permanently as newer mail arrived ahead of it |
| Dedup matched **any** prior `ap_scan_log` row, and `continue`d **before** labelling | A message that errored once was skipped on every later run — and never labelled, so never dropped from the query |

Between them **23 of 29 pending messages were stuck**, hiding 11 real vendor
invoices (AlsoEnergy renewals, Google Voice) plus the Panel Polishers bill. An
`error` result is now retried, the skip path re-applies the label to self-heal, and
the backlog drains oldest-first. `tests/unit/test_ap_fetch_backlog.py` pins all of it.

Note the Completed label means "AP has processed this message", **not** "a human
dealt with it" — it is applied whatever the outcome, including when every
attachment went to `_Review`.

### What never reaches the review queue (2026-12-11)

The queue held 213 rows, nearly all noise. Three routes now keep it out, and
each leaves the document reachable somewhere:

- **Our own correspondence is not AP.** Both AP Gmail filter arms negate
  `(from:<tenant domain> -from:<relays> -subject:fwd -subject:fw)`
  (`core/gmail_intake._internal_correspondence_clause`). Arm A matched
  "invoice" anywhere in the body, so every internal thread with a PDF was
  labelled AP and archived (108 rows). A forward stays in — staff inject bills
  that way — and so does a group relay (`'Acme Pest' via Operations`), derived
  from company-profile `notification_email` plus mail-routing
  `ap.relay_senders`. **Filters change only when `scripts/gmail_intake.py
  --filters` runs, and never retroactively.**
- **AR goes to the AR labels, not to review.** The classifier has
  `ar_invoice` (the biller is our parent or an LLC) and `ar_remittance` (the
  PAYEE is ours); a regex payment-notice hit asks the model which way the money
  moved, and an unsure or unavailable answer stays `payment_notice` in review.
  An AR document gets no row and no Drive copy; the message gets the AR
  labels (parent + Invoices / Paid, and INBOX back on Gmail when
  `ar.keep_in_inbox`) in the same call as Completed, after the commit. An
  AR-only message logs `ar_routed`, which `NO_ROW_RESULTS` keeps out of the
  `--requeue-lost` mailbox sweep. With no AR label tree configured, AR
  documents stay review rows.
- **A bill's companions are not review rows.** When a message yields an
  invoice, its readable `report`/`other` PDFs (a site survey beside the bill —
  47 rows) are listed in the scan log and left in the email. A PDF with no text
  is never "supporting": it may be a second bill.

- **A bill that is not a PDF is named, not buried** (2026-12-13). Step 1
  parses PDFs only, so a Word / spreadsheet / photo attachment is a review row.
  When its filename, its Office text (`.docx`/`.xlsx`, stdlib zip read) or the
  subject says invoice (`step1_fetch.non_pdf_invoice_signal`; a clipboard image
  like `image001.png` does not inherit the subject) it is `non_pdf_invoice`,
  else `non_pdf_attachment`. The Review Queue badges `non_pdf_invoice` INVOICE?,
  sorts it first, and a bulk "dismiss all" leaves it out unless ticked or
  filtered to by its own chip. A real O&M bill sent as
  `INV#<n> <site>.docx` sat under the generic label and was dismissed with the
  noise; once paid, it was filed by setting the row's `vendor_folder` and
  running the job with `--closeout-only` (step 4 files `paid` rows with no
  `filed_path`). Pinned by `tests/unit/test_ap_non_pdf_invoice.py` and
  `tests/e2e/test_ap_review_bulk_browser.py`.

Pinned by `tests/unit/test_ap_step1_routing.py`, `tests/unit/test_gmail_intake.py`
(`TestInternalCorrespondence`) and `modules/ap-checker/tests/test_classifier.py`
(`TestPaymentDirection`). None of this touches rows already in review; clear
those with the queue's bulk bar.

### One folder per vendor; the weekly audit proposes, a person approves (2026-12-13)

Step 4 asked Gemini for a folder per invoice and nothing compared the answers:
one insurer's seven per-LLC bills went to five folders, two named after our
own LLCs (the LLC is the most prominent name on a per-project bill), and one
to `_Unrouted`. Real bills dismissed from review were never seen again.

- **`ap_db.vendor_folder_registry`** (`folder_registry.py`) — step 4's level
  1r, below a row's own `vendor_folder` and above VENDOR_MAP and Gemini: a
  registered vendor is filed to its folder with no model call. A vendor's
  first filing records a `proposed` entry; only a `confirmed` one (a person)
  replaces an entry. **Per-site O&M folders (`OM - <site> - <vendor>`) never
  enter it** — the O&M cost scan takes the project from that folder name, so
  one registry folder would pile a multi-site vendor's bills into one site.
  A table missing on an old database is tolerated (savepoint), not fatal.
- **Step 5, `step5_audit.py`**, runs on the scheduled full run (Monday) and
  `--audit-only`; an on-demand pull (`--no-summary`) skips it. Code finds the
  suspects (unrouted bills, a vendor in several folders, a folder named after
  our entity, an O&M vendor with bills outside its site folders, a new
  vendor's first folder, set-aside documents with invoice signals); the model
  is asked only to name a folder (`ap_filing_folder_propose_*`) or to say
  whether a set-aside document is a bill we owe (`ap_filing_bill_screen_*`,
  capped by `audit.max_screens`). It writes `filing_audit_findings` and seeds
  `proposed` registry entries where a vendor's filed history already agrees —
  **never an invoice row**.
- **Only a person acts** (AP Tools → Filing Audit, admin/finance,
  `step5_audit.apply_finding`): an approved refile confirms the vendor's folder
  and points the rows at it, then starts `--closeout-only`, which moves the
  files (`filed` → `approved` → `filed`; `paid` stays `paid`); a restore sends
  a PDF to `fetched` and a non-PDF back to `review`. A rejected fingerprint is
  never raised again; an open finding the checks no longer produce becomes
  `resolved`; a document the model does not call a bill is stored `cleared`
  so it is asked about once. An unavailable model stores nothing.
- **A payment-notice phrase no longer beats the model** (`classify_pdf`): a
  law firm's "remittance advice" tear-off and a "payment notice" footer sent
  real bills to review. When the model reads the page as an invoice we owe it
  wins; unsure or unavailable keeps the regex verdict.

Pinned by `tests/unit/test_ap_filing_audit.py`,
`tests/integration/test_ap_filing_audit_pg.py`,
`tests/e2e/test_ap_filing_audit_browser.py` and
`modules/ap-checker/tests/test_classifier.py`.

### `paid` is a terminal status; a backfill is the only writer

Vendor invoices that arrive through an internal Google Group (`'Acme Pest'
via Operations <operations@…>`) never carried the intake label, so ap_db never
saw them — Acme Pest, Bright Line Electric, Ridgeline, Lakeside USD 12 and the
Pine Hollow host, found 2026-11-09 by the O&M vendor-correspondence scan, all
paid by hand months earlier. That scan now labels vendor invoices, so AP
ingests them; ingesting a seven-month-old settled bill through the normal flow
would queue it for approval. `run-ap-checker.py --historical-paid-days N`
(wrapper flag of the same name) makes step1 flag rows whose EMAIL is older
than N days `historical`; step2 parses them for the record and lands them as
`paid` with `paid_at` and a note; step4 files their PDF and leaves them
`paid`. The flag is never set on a scheduled run, so an old invoice a human
labels by hand still goes through approval — "older than 60 days" is only
"paid" when an operator says so. `paid` is excluded from the Open list, the
active-duplicate checks and the Dismiss button.

### The scan log is a ledger; a deleted row is re-queued from it

`ap_scan_log` records every message intake processed and what it saved. On
2026-10-13/14 the Inbox Triage "Delete all missing records" action hard-deleted
~219 `invoices` rows (Postgres counted 273 inserts / 219 deletes since the
08-14 stats reset) — rows orphaned when their PDFs were filed into vendor
folders by hand — and ap_db kept no record of 45 invoices it had ingested. The
messages still carried `Acme-invoice/Completed`, so intake never looked again.
`run-ap-checker.py --requeue-lost` (wrapper flag of the same name) finds every
message whose latest scan-log verdict is a saved row that no longer exists,
removes the Completed label, records `requeued`, and step 1 (which now retries
`error` AND `requeued`) re-ingests it in the same run; with
`--historical-paid-days` the old ones land as `paid`. Step 4 never duplicates
a PDF a paid row's vendor folder already holds — it drops the inbox copy and
keeps the filed one, because the O&M PDF scan counts every file. And
**nothing deletes an invoice row any more**: the dashboard delete action and
`scripts/dedup-cleanup.py` set `status='deleted'` (hidden from every list and
every dup check, row kept with its `gmail_message_id`), the route still
refuses a `filed`/`paid` row (409: dismiss instead), and each one writes a
`deleted` scan-log row. `--requeue-lost` also sweeps the MAILBOX: every
message carrying the Completed label with no row of any status is re-queued
(a soft-deleted row is a decision, not a loss; a `skipped` no-PDF verdict is
left alone), so the whole label history can be refilled, not only what the
scan log remembers.

### Fetch on demand from the GUI

`⟳ Fetch from email` in both AP sub-tabs runs the pipeline (steps 1→2→4,
`--no-summary`) on demand — `POST /api/ap/fetch-mail`, then the client polls
`GET /api/ap/fetch-mail/status`. It is **admin AND finance** while
`/api/execute/<agent>` stays admin-only, and the difference is the safety
argument: `/api/execute` turns an arbitrary flag dict into argv, this route's
argv is a server-side constant a request body cannot influence.

It cannot be synchronous — the run takes minutes (`max_emails_per_run` is 200,
and every message costs an attachment download, a Gemini classification and a
Drive upload), which is far beyond any HTTP timeout. **Progress is measured from
SERIAL ID WATERMARKS**, one on `runs` and one on `invoices`, never from a
timestamp: `runs.started_at` is a naive container-local `datetime.now()` written
by whichever container ran the agent — the job's in cloud, the dashboard's
locally — so a timestamp comparison spans two clock domains.

**A Review document is not an invoice.** The status poll returns `new_invoices`
and `new_review` separately. The first live production fetch pulled three of our
own outbound PPA invoices (correctly classified AR, routed to `_Review`) and
ZERO payables; a single total reported "3 new invoices" to an operator with
nothing to approve. The count also excludes `gmail_message_id LIKE 'manual:%'`,
which `api_ap_inbox_import` writes — otherwise a triage import running alongside
a fetch is reported as mail that arrived.

**A concurrency guard refuses a second fetch while one is in flight**, bounded at
20 minutes because `reap_orphaned_runs` only clears a stranded `running` row
after six hours — keying on status alone would let one container rebuild lock the
button out for the rest of the day. The harm it prevents is *not* a DB race (AP
is on Cloud SQL; `db_init.save_db` is `commit()` + `close()`): it is a duplicate
Drive PDF, because `save_invoice_to_inbox` picks a free filename with a
`while store.exists(...)` loop **before** the
`ON CONFLICT (gmail_message_id, attachment_filename)` insert.

### Parse on demand — the GUI parses a `fetched` row now

`POST /api/ap/parse` runs `step2_parse.py --invoice-id N` **synchronously** in
the dashboard container and returns the extracted fields. Both AP screens drive
it: Inbox Triage's per-row ▶ Parse and per-folder ▶ Parse All, and AP Invoices'
per-row ▶ Parse now and bulk ▶ Parse queued (N). There is no job dispatch and
no status poller — the work is bounded (measured 8.8-12.4 s in production,
2026-10-13) and dispatching would mean a second `ap_checker` execution for one
row.

Three rules keep it safe, each from a measured failure:

- **Status gate.** `step2_parse.parse_invoices(invoice_id=N)` selects the row
  *regardless of status*, so the route allows only `fetched` and `error` (what
  Retry leaves) and answers 409 otherwise. Without it a stray call re-parses a
  `pending_approval` row and overwrites the fields a human already checked.
- **The 25 s bound.** The IAP load balancer cuts every request at 30 s
  (`sipp-dashboard-backend`), so the timeout is 25 s, not the old 120. Past the
  ceiling the browser got a 504 while the request ran on unwatched and its
  result was never shown. `subprocess.run` **kills** the child on timeout, and
  `step2_parse` commits only at the end (`save_db`), so a killed parse leaves
  the row as it was (`fetched`, or `error` for a retry) — the response reports
  that status rather than claiming progress that is not happening.
- **One AP run at a time.** The route refuses while `_ap_fetch_running_run()`
  reports a run in flight (409), the same guard and message as *Fetch on
  demand*. A full run's Step 2 parses the same `fetched` rows, so a manual parse
  racing it is duplicate Gemini calls on one row.

Known limitation: on Cloud Run the `runs` row is written by the job container
seconds after a trigger returns, so two triggers inside that window both pass
the in-flight guard. The client-side disable covers the single-operator case.

**One bad row cannot sink Step 2 — and that needs a SAVEPOINT, not just a
`try`.** Each row is parsed inside `SAVEPOINT step2_row`. The whole step is one
Postgres transaction (that single commit is what makes a killed parse
harmless), so a *server-side* error in one row's UPDATE — a statement timeout,
a deadlock — aborts the transaction. With only a `try/except`, the handler's
own `status='error'` UPDATE then raised `InFailedSqlTransaction`, escaped the
loop, and rolled back every good row parsed before it. Mocks cannot show this;
`tests/integration/test_ap_parse_now_pg.py` reproduces it on a real database.

`invoice_id` must be a positive integer or its decimal string: `int()` alone
accepted JSON `true` as invoice 1 and truncated `231.9` to 231.

### Trash All — files only, inside the inbox, 10 per request

`POST /api/ap/inbox-trash-batch` takes at most `_AP_TRASH_MAX_BATCH` (10)
paths; the client chunks to the same number. A Drive move costs ~0.65 s
(measured read-only against the production inbox, 2026-10-13), so 25 projected
past the 15 s target and close to the 30 s load-balancer cut.

A source must be a **file** below the inbox root. `_ap_inbox_safe_path` allows
the bare root because it is a valid move *destination*, so sources also go
through `_ap_trash_source_errors`, which refuses the root and any name its
parent lists as a folder (one `list_folders` per distinct parent; a listing
failure fails closed). Without it, a folder reached `store.move`, Google
Drive's file-only lookup raised `FileNotFoundError`, and the batch reported
`already_gone` for a move that never happened. Paths with leading/trailing
whitespace are refused, not stripped, and `_Trash` matches in any case.

### Nothing may be reachable from nowhere

`/api/ap/invoices?status=open` excludes `status='review'`. The review queue used
to *also* exclude `classification IN ('payment_notice','credit_memo')` as "AR,
not AP". Together those two filters produced rows that existed in the DB with
their PDF in Drive and appeared on **no screen and under no button** — invoice
#203 (`Invoice 40647 from Northwind Accounting`) was invisible from 2026-08-17, and
every PPA invoice the AP mailbox receives lands in the same hole.

The only exit from `review` is a human pressing Promote or Dismiss on a screen
that shows the row, so hiding it is not a filter — it is a dead end. The queue
now returns every `review` row and the UI sorts AR items last with a badge,
keeping both action buttons; visible-but-un-actionable is the same bug wearing a
hat. Pinned by `tests/unit/test_ap_review_queue_visibility.py`. **"Not my queue"
is a reason to sort something to the bottom, never a reason to make it
unreachable.**

### `_Review` and `_Unmatched` are different folders

Step 1 sends an unmatched-vendor **invoice** (status `fetched`) to
`paths.unmatched_folder` (default `_Unmatched`) and a non-invoice **document**
(status `review`) to `_Review`. They used to share `_Review`, which put "please
pay" and "please ignore" in one list with Parse and Promote buttons side by
side. Inbox Triage renders `_Unmatched` as *Invoices — vendor not recognised*
with **no Trash All**, because those files belong to live rows.

`match_vendor_folder(..., fallback=...)` is the one switch; the non-invoice path
keeps the `_Review` default. Existing production files are **not** migrated — a
folder move is a human's call.

**A new control folder belongs in `_common._SPECIAL_FOLDERS`.** That set
(`_Review`, `_Trash`, `_Unmatched`, `_Unrouted`) is what `list_vendor_folders`
excludes. `_Unmatched` shipped without an entry, so the first unmatched invoice
would have turned it into a "vendor" offered to Step 1's Gemini match and to
the dashboard's suggest-vendor. A tenant that renames `paths.unmatched_folder`
is covered by Step 1 passing `exclude=`.

### `dismissed` is a human click, one-way, and destroys the reason

Only these writers set it, all `@require_role("admin","finance")` routes:
`POST /api/ap/dismiss` (the ✕ on an AP Invoices row),
`POST /api/ap/review-reclassify` with action `dismiss`, the Review Queue's bulk
bar `POST /api/ap/review-bulk` (both through `_reclassify_review_row`), and the
Inbox Triage trash (`_ap_trash_batch`) when it trashes a `review` row's PDF.
**No agent or scheduled job ever writes it** — so a dismissed row was always a
person, which is worth knowing before assuming an automation bug. A bulk
action writes an `ap_review_bulk` audit event naming the ids it changed.

`POST /api/ap/dismiss` sets `error_message=NULL`, so dismissing from the Open
list **erases the Gemini classification rationale**. The review-queue paths and
the trash writer **preserve** it (review-queue since 2026-12-11): the rationale
is the only record of why intake let the document in, which is what an
intake-noise review reads.

**The Review Queue is acted on in bulk.** It held 213 rows on 2026-12-11, nearly
all noise. Kind chips and a text box filter it; the bar on the right acts on
the TICKED rows, or on every row the filters show when none are ticked, and
never on a hidden row. Requests are chunked to `_AP_REVIEW_MAX_BATCH` (promote
10 — a Drive move per row — dismiss 100), each row commits alone, and a row
that is refused or gone is reported rather than counted. The queue's cap is
2000; at 200 it had hidden 13 rows. Pinned by `tests/unit/test_ap_review_bulk.py`
and `tests/e2e/test_ap_review_bulk_browser.py`. There is no Undismiss: the row leaves the Open list,
is not in the review queue (which selects `status='review'`), and
`/api/ap/retry` accepts only `status='error'`. Recovery is an UPDATE back to
`status='fetched'` — the pipeline then reparses and re-derives vendor, amount
and classification rather than restoring a guess — or a re-import from AP Inbox
Triage, which works because both dedup guards treat `dismissed` as not-active.

## Console Logs Are Colourless Off a TTY

`structlog.dev.ConsoleRenderer` defaults to `colors=True` **unconditionally** (26.x)
— it does not check for a terminal. The dashboard runs every agent with
`capture_output=True` and renders the result into a `<pre>`, so the AP Tools page
displayed its whole output box as raw `\x1b[2m\x1b[32m…`, and the same escapes were
stored on the run record and fed to the supervisor LLM.

`core/logging_config._want_colors()` now gates colour on `sys.stdout.isatty()`
(`NO_COLOR` / `FORCE_COLOR` override). `strip_ansi()` is applied where the dashboard
reads a child's output — one call in `_stream_local` covers the run popup,
`runs.stdout` and the supervisor prompt — because a stale image or a third-party
library can still colour unconditionally.

## infra_check — the Exit Code Is Part of the Output

`RED` (a check in `core/infra_checks.py::CRITICAL_CHECKS` failing) exits **2**;
`YELLOW` and `GREEN` exit **0**. YELLOW's zero is deliberate — a non-critical
credential expiring is news for the dashboard, not a reason to fail the agent
and block every agent behind it through `Supervisor.can_proceed`.

**The convention is printed in the run's own stdout**, because that is all the
reviewing LLM sees. Run #1011 was graded `failure / high` on `returncode=0` with
an empty `key_findings` — the log checker found nothing; the model objected that
*"a health check with failures or warnings should typically return a non-zero
exit code"*, reasoning from a general convention because the output stated none.
#1014 and #1026 emitted the same shape and passed, which is what made it look
transient. Don't remove the exit-code note, and don't make YELLOW non-zero.

The note is load-bearing, not decoration. Run **#1085** reproduces #1011's exact
shape (YELLOW, 2 failing, rc=0) and is approved `success / low`, with the model
quoting the note back as its reason. Delete it and #1011 returns.

**The dashboard probe waits out a cold start.** The production dashboard
scales to zero overnight, so the scheduled 06:30 run is its first request of
the day. With one 10 s attempt the check was RED on every scheduled run from
2026-11-03 to 11-11 (10.1 s each) while every daytime run passed. The IAP probe
now allows 25 s (under the load balancer's 30 s cut) and retries once after a
timeout; an HTTP answer — a redirect, a 5xx — is never retried. Pinned by
`tests/unit/test_infra_check_dashboard_cold_start.py`.

`CRITICAL_CHECKS` lives in `core/` because the agent and
`dashboard/blueprints/ops.py` both read it and their two copies had already
drifted — the dashboard's omitted `cloud_sql_finance`, `dashboard_local` and all
four `schema_*`, so a run the agent graded RED painted the panel YELLOW. Same
rule as the schema routing: one definition, the readers import it.

## Ticket Identity — Report, Never Repair

`scripts/report_ticket_identity.py` finds tickets whose `inverter_id` FK
contradicts the inverter their name says, and **writes nothing**
(`tests/unit/test_ticket_identity_report.py` fails the build on an
INSERT/UPDATE/DELETE). An `inverter_id` is what a dispatch, quote, approval and
vendor invoice all hang off, so re-parenting one rewrites that history — a human
decides, same rule as `scripts/extract_covenants.py`.

Its proposals match on the **normalised name exactly, never fuzzily**. Fuzzy
matching is the defect: `1-parse-alsoEnergy.py::_find_registry_inverter` tier 3
scores `difflib` ratio ≥ 0.6, and "SMA CORE-1 62kW - Inv 2 capacity (DC)" against
"SMA CORE-1 62kW - Inv 1" is ~0.97 — everything agrees except the digit that *is*
the device. `core/inverter_names.py` holds the one normaliser both use; it
deliberately strips the measurement-point suffix and keeps the unit number.

## Microsoft Graph — Mocks Cannot Validate This Layer

The OneDrive/SharePoint backends were covered by mocked tests for months and
were **completely non-functional**. Four defects, found in one afternoon the
moment the suite ran against a real tenant (2026-08-11), fixed in PRs #100–#103:

1. `client.me.drive.root` — `DriveRequestBuilder`'s whole surface is `get()`.
   `root` lives on `drives.by_drive_id(<id>)`.
2. App-only credentials could not address a drive **or a mailbox** at all.
   `/me` **does not exist** without a signed-in user, whatever permissions are
   granted — Graph answers
   `400 /me request is only valid with delegated authentication flow`. Storage
   takes `user_id` (`/users/{upn}/drive`) or `site_id` (`/sites/{id}/drive`);
   `MicrosoftProvider` mail takes `user_id` / `mailbox` (`/users/{upn}`).

   **The mail half survived hours longer than the storage half**, because the
   storage fix was applied to the one call site a test happened to reach rather
   than to the pattern — all 21 mail calls still said `client.me`.
   `test_no_graph_provider_hardcodes_the_me_endpoint` now sweeps every Graph
   provider and permits `client.me` only inside the addressing helper, where it
   is the correct delegated fallback. When a Graph defect is found, grep for the
   shape before closing it.
3. `_run()` called `asyncio.run()` per call, closing the loop that httpx's
   connection pool was bound to, so the **second** Graph call died with
   `RuntimeError: Event loop is closed`. One persistent loop now.
4. Item addressing cannot be chained: `children.by_drive_item_id()` is really
   `by_drive_item_id1` and returns a *reduced* builder (no children, patch or
   delete); `root` has no `children`. Every hop re-addresses from the drive via
   `_DriveItem`. And Kiota bodies must be **model objects** — a dict raises
   `'dict' object has no attribute 'serialize'`.

Mail had the same `/me` defect and **no live coverage at all** until W4.3.
Once reachable, two more surfaced: `BodyType.TEXT` does not exist (the members
are `Text` / `Html`), and Graph's `$search` value must be **quoted** —
`$search="subject:foo"` — so even the operators the protocol documents as
portable returned `400 Syntax error`. `tests/live/test_graph_mail_live.py`
covers drafts, send, categories and search against a real mailbox, and pins the
drafts-never-prefixed rule on the Microsoft provider for the first time.

**A label work-queue is structural, not a query string.** "Tagged X, not yet
tagged X/Completed" is what every intake agent asks, and it has no portable
spelling: Gmail wants `label:X -label:X/Completed`, Graph has neither `label:`
nor leading-minus negation. `fetch_messages(labels=[...], exclude_labels=[...])`
lets each provider compile its own dialect — Gmail to the query string, Graph to
an OData `$filter` over categories. Use `$filter`, never `$search`, for a queue:
`$search` is relevance-ranked, and a queue that drops a message for ranking
poorly starves exactly the way AP intake did on unpaginated reads.

**Graph delta cannot express that queue** — measured 2026-08-11, not assumed:
`/messages/delta` mailbox-wide is rejected outright (`Change tracking is not
supported`), and the folder-scoped form accepts neither `$filter` nor
`$orderby`. The AP queue is category-scoped and spans folders by design, so
delta would silently miss messages. It is the right tool for a folder-based,
high-volume pipeline; it is the wrong tool here, and wiring it in would
reintroduce the starvation the pagination fix cured.

**Query portability is partial, and `base.py` now says exactly how far it
goes:** `from:`, `subject:` and plain text work on both; Gmail's `label:` and
`-label:` do not exist in KQL.

That is why `step1_fetch.py` does **not** build a query string. It passes
`labels=[src]` / `exclude_labels=[src/Completed]` and each provider compiles its
own dialect. **AP intake therefore runs on both backends** — verified live
2026-08-11 against `ap.test@ContosoLLC.onmicrosoft.com`: a message tagged
`Acme-invoice` appears in the queue, and once tagged `Acme-invoice/Completed` it is
excluded, so the OData `$filter` has the same semantics as the Gmail query. An
earlier version of this paragraph said AP intake was "Gmail-only until that is
translated"; it was translated, and the note outlived the defect. Do not use a
raw `label:` string here — that is what would make it Gmail-only again.

**The cause of all four was the same:** the fakes were written to match the
code, so they only proved the code matched itself. `tests/unit/
test_provider_abstractions.py`'s fakes now mirror the real class surfaces, with
the introspected shapes recorded in comments and dict bodies rejected outright.
Don't flatten them back.

Run the live suite after any change to `core/providers/storage/_graph_base.py`.

**And Gmail was no better — it just had no live suite to prove it.** Gmail is the
DEFAULT backend and had zero live coverage until 2026-08-11; every Gmail test
injected a fake service. `tests/live/test_gmail_live.py` found a real defect on
its first run: `GmailProvider` wrote `mime["to"]` / `mime["subject"]` **lowercase**,
Gmail stores header names verbatim, and `_to_message` looked them up
case-sensitively as `"To"` / `"Subject"`. So **every message the platform sent came
back from `fetch_messages()` / `get_message()` with `subject=""` and `to=[]`**,
while `Date` and `From` — the two headers Gmail adds itself, capitalized — came
back fine. Inbound mail was unaffected, which is exactly why it survived: senders
use canonical casing, so the only broken messages were our own.

No mock could catch it. A fake returns whatever casing the test author typed.
The fix is both halves: senders write canonical casing, and `_headers()` keys
everything lowercase because a correspondent may use any casing at all.

## Asset Terms Extraction — Chunking, Envelope, Page Numbers

`extract_document` splits a PDF at **25 pages** (`CHUNK_PAGES`, the same bound
`scripts/extract_covenants.py` uses) so a partial read can never masquerade as
"no terms". Three rules keep that honest, and all three were broken until
2026-08-11 — the leg had **never once run**:

- **The response envelope is not guaranteed.** `gemini-2.5-flash` answers with a
  top-level JSON *list* of field records, which is what `EXTRACT_SYSTEM` asked
  for; the parser wanted `{"fields": {...}}` and died with
  `'list' object has no attribute 'get'` on every PDF. The prompt now states the
  envelope and `_normalise_extracted_fields` accepts all four plausible shapes.
  Don't tighten it to one — an LLM's output shape is a convention, not a
  contract.
- **An empty answer is not a missing answer.** `[]` means "these pages state
  nothing", which is the common case. Scoring it as a failed chunk made every
  ordinary document report "only 25/60 pages read", and a warning that fires on
  everything stops being read. `_chunk_answered` keeps the two apart.
- **Page numbers are excerpt-relative.** Each chunk is a standalone PDF whose
  first page is 1, so a clause on page 28 comes back as page 3. The per-chunk
  prompt pins the convention and `_offset_pages` adds the offset. The quote
  proves the extraction; the page number is what sends a human to the clause.

**Every fixture in this area must be written from what the model actually
returns, never from what the parser wants.** Nine mocked tests passed against
completely non-functional code because they were written the other way round —
the same way the Graph fakes hid four defects.

## Entity Calendar — API, Not a Browser

`modules/entity-calendar/scripts/incorp_api.py` talks to the InCorp EMS backend
directly; there is no Playwright anywhere in this path, and `infra_check`'s
incorp probe uses the same client. Two non-obvious details, both load-bearing:

- **`ems-account-id` header.** Endpoints under `/api/` (unlike `/ems/`) reject a
  request carrying only the session cookie with **HTTP 500
  `{"message": "Access restricted."}`** — which reads like a server fault, not a
  missing header. The value is `accountId` from `GET /ems/profile`.
- **Responses are double-encoded JSON.** `/ems/profile` and
  `/api/calendar/page` return a JSON *string* containing JSON, so `resp.json()`
  yields `str` and indexing it raises `string indices must be integers`.
  `_unwrap()` decodes until it stops being one.

There is no CSRF or anti-forgery token, which is what makes the browser
unnecessary. The old scraper clicked `.topbar-login` on the marketing site, then
the "Calendar" rail nav, and intercepted the XHR — three vendor-owned selectors,
all of which broke (runs #959 and #1004 on the nav, then `.topbar-login` itself
once incorp.com was rebuilt in Tailwind).

**Fetch everything, then reconcile.** `calendar_items()` checks its count against
the server's own `total` and raises on a short read. The old code took whatever
single page the React app happened to request and called the shortfall
"by design", silently dropping 8 of 33 events. `pageNumber` does work, but the
server's sort is **not stable across pages** — an item on the boundary came back
on both page 0 and page 1 — so paging is a fallback only, and it de-duplicates
by item id.

**Overdue is not the same question as upcoming.** Reminders gate on
`completed_at IS NULL` (InCorp's `dateTimeCompleted`), not on a date window:

| State | Rule |
|---|---|
| Due within 14 days | Reminds once — `reminded_at IS NULL` stops daily repeats |
| Past due, still open | Reminds **every run**, ignoring `reminded_at`, until InCorp reports it filed |

The old `WHERE event_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 14` meant an
unfiled annual report went silent the day after it was due; the dashboard's
`WHERE event_date >= CURRENT_DATE` hid the same rows from the screen. Both are
fixed — don't reintroduce a date-only filter. This is why the agent fetches
completed items too: it has to *see* a completion to stop alerting.

## Shared Foundations — Degraded Is Exit 2, Isolation Is a Savepoint

From `docs/internal/AGENT_HARDENING_PLAN.md` (a review of all 25 agents). Five defects
recurred across agents, so each now has ONE definition to import:

- **`core/run_health.py::RunHealth`** — exit **0** = inputs complete, **2** = ran
  but DEGRADED (an input unreachable/empty where it must not be, or a required
  side effect did not happen), **1** = crashed. `print_summary()` prints the
  convention because stdout is all the reviewing LLM sees. Do not print "(!)" and
  exit 0.
- **`core/db_items.py::per_item(conn, name, health=...)`** — a SAVEPOINT per item
  so one server-side error cannot abort the batch's transaction (AP Step 2's
  lesson, reusable). **Commit, then acknowledge**: label/draft/Drive-move only
  after the item's rows are committed.
- **`core/script_loader.py`** — scripts are hyphen-named, so `import llm_helper`
  can never work. Three O&M scripts did it inside `try/except ImportError`, so
  the LLM tiers (site match, reply analysis, subject parse) had never run and
  nothing said so. `try_load_script` loads by path and logs which path is on.
- **`core/providers/monitoring/errors.py`** — drivers raise
  `ProviderAuthError` / `ProviderUnavailable` instead of returning `[]`;
  `SiteFetchResult` separates `ok_sites` from `failed_sites` so "no alerts" and
  "could not ask" differ.
- **One definition per rule:** `core/mail_text.py` (quoted-history stripping,
  vendor-from-sender incl. Google Group relays), `core/site_resolver.py` (a match
  only when UNIQUE; never rewrites the caller's name), `core/finance/period.py`
  (`previous_period`: on 2027-01-05 the DSCR monitor computed 2027-12),
  `core/money.py` (`parse_amount` / `parse_date` return `None`, never a default
  — `"1.234,56"`, `"(1,234.56)"`, `"-$5"`, `"2026-13-45"`).

Pinned by `tests/unit/test_foundation_helpers.py` and
`tests/integration/test_per_item_pg.py` (real Postgres; skips without it).

## Agent Hardening — Rules From the 2026-11 Review

Each rule below came from a defect found by `docs/internal/AGENT_HARDENING_PLAN.md` (a review of all 25 agents) and is pinned by the tests named in its PR. Shared helpers are described under *Shared Foundations* above.

### Orchestration

**The exit code bounds the verdict.** 111 `infra_check` runs with `returncode=2` (RED) were stored as `success`: the LLM review's `approved` overwrote `runs.status` whatever the process exited. `Supervisor._clamp_to_exit_code` now caps the verdict by `core/exit_contract.py` (the single per-agent source; non-zero is red unless the contract says yellow), and an LLM reply lacking `approved` falls to the rule engine rather than being stored. Pinned by `tests/unit/test_orchestration_truth.py::TestVerdictIsBoundedByExitCode`.

**The agent loses the race to its own clock, never to Cloud Run's.** A job timeout of 1800 s with a 3600 s agent timeout killed the container before `finish_run`. Infra injects `SIPP_AGENT_TIMEOUT = job timeout - 120` (`core/proc.py::agent_timeout_for_job`), a SIGTERM handler records rc=-15, and a timer reaps `running` rows older than 75 min. All subprocess launches use `core/proc.py` (own session, `killpg`) so wrapper sub-steps die with the wrapper.

**Jobs share a 25-connection database.** Cloud Run jobs set `DB_POOL_MAX=2` (the dashboard keeps 5), and `db/connection.py` retries pool creation, `getconn` and a direct connect for ~30 s on slot exhaustion (`remaining connection slots are reserved` / `too many clients`); any other error raises at once. Schedules are staggered so no two jobs start in the same minute (06:00/06:05/06:10, 07:00/07:05/07:10, Monday 08:00/08:10, 5th 08:00/08:10); `meter_trueup` runs on the 2nd at 08:30, after `sipp-kpi-backfill` completes the month it compares. Pinned by `tests/unit/test_db_slot_retry.py`.

**One run of an agent at a time.** `RunHistory.running_run` guards `/api/execute` (409) and `cmd_run` (exit 4, `--force`). `runs.triggered_by` comes from `SIPP_TRIGGER`; `runs.args` is the full argv.

### Platform agents

> **A reminder is "sent" only when the mail left.** `entity_calendar` stamped `reminded_at` after `send_reminder` printed "skipping" on a mail failure, so an upcoming filing never reminded again. `send_reminder` returns a bool; only True marks; unsent reminders exit 2. Events are keyed on InCorp's item id (`incorp:<id>`); an open row a complete fetch no longer contains is `superseded` (a status, never a delete). `calendar_items` requires `total`.
>
> **Unknown is not zero (storage_monitor).** A failed or empty BESS fetch writes no `bess_daily_summary` row: a zero row blocks every later backfill ("summary already exists") and reads as an idle battery.
>
> **bank_downloader exit codes:** download 3 = a download attempt failed, rename 4 = files left unidentified; `run-monthly` files what did download and exits with the worst code; its subject is built from counts and `NO STATEMENTS` is not COMPLETED.

### O&M mail, threads and dispatch

**Vendor correspondence confirms only what it can date.** `7-vendor-correspondence` sets `vendor_confirmed` only when the ticket was dispatched (`dispatch_email_sent_at`) before the message, is DISPATCHED/PARTS_PENDING (never MONITORING — Action 1 selects MONITORING only), and is not one of several telemetry candidates for the same message. Otherwise the message is evidence only. Production tickets 153/258/259/260/325 were confirmed by reports older than their dispatch.

**A draft is recorded before it exists.** `core/db_items.create_draft_once` commits a `dispatch_log` row `draft_pending`, creates the draft, then marks it `draft_created`. A pending row found later is adopted (draft looked up by exact subject) or refused (`DraftPendingError`) — never silently duplicated. State that depends on a draft (quote amount, reply clock, DISPATCHED) is written only after the draft succeeds.

**An unsent draft is not "no response".** `3-dispatch._live_thread_state` distinguishes live / unsent / none / unknown; escalation is drafted only for a live thread, with the clock starting at the real send. Unsent drafts and UNASSIGNED vendor reports lead the daily status email.

### AR and PPA

> **A partial AR match is a guess, not a payment.** `3-match-ar.py` writes `ar_matches` only for a partial (never `deposit_invoice_links`) and re-evaluates `partial` every run; a linked partial took the deposit out of circulation so the invoice it really paid stayed unmatched forever. Open AR = unmatched + partial shortfall.
>
> **PPA step 3 never drafts what a human already sent.** `draft_disposition()` returns draft | sent | gone | unknown; when the draft is gone it searches Sent by EXACT subject and records `invoice_drafts.status='sent'`. `unknown` (mailbox unreachable) drafts nothing. Step 3 exits 2 when any mapped LLC is not drafted/sent; `run-pipeline.py` still archives and exits 2.
>
> **`--dry-run` in AR and PPA:** AR wraps its connection (`DryRunConnection`: commit no-op, close rolls back) and sends nothing; the PPA pipeline passes `--no-db` to step 2 and sends no status email.

### O&M weekly report and costs

`invoice_history` QBO rows are keyed on `(qbo_txn_id, project_co, cost_type, qbo_line_key)` (unique index), never `notes LIKE '%qbo:<id>%'` — id 12 matched 123 and 1234. A Gemini outage is `unavailable`: allocate for the run, persist nothing. A QBO row that vanished from a successful full fetch is `status='void'` with amount 0 (never deleted); credits are recorded, not skipped.

**A QBO query ends on a short page, never on `totalCount`.** QBO returns `totalCount` only for `SELECT COUNT(*)`; the two hand-written readers defaulted it to the page length and so stopped after page one. `fetch-qbo-costs.py` queries every Purchase since 2021 oldest-first, so from late 2024 it saw only the 1000 oldest: no PM / insurance / accounting cost reached `om_weekly` after 2024-11, and the reconciliation voided two real 2025 PM rows (2026-11-11) because a truncated fetch looked complete. `core/qbo_query.py::qbo_query` is the one reader (it raises rather than truncate); `tests/unit/test_qbo_query_pagination.py` drives it with QBO-shaped pages and fails if a script paginates QBO by hand.

**Every QBO payee is classified, not only the named ones (2026-12-02).** The fetch knew only `vendor_type_map` vendors, so an unmapped panel-washing contractor paid a five-figure sum through QuickBooks never reached `om_weekly`. No payment is made through QBO: every vendor is paid by online bill pay at the bank, and QBO's Purchases are the bank feed's record of it, categorised with payee + expense account (cash basis: dated when the money left). The rare QBO BillPayment is split over the paid Bill's lines (id `BP<payment>-B<bill>`) and DROPPED when a Purchase to the same vendor for the same total lies within 7 days (`drop_bank_recorded`) — a Bill entered in QBO plus the categorised bank line is one payment, and the bank record wins. Every payee not named for PM / insurance / accounting is screened per (vendor, expense account) pair by the LLM (`config/prompts/om_qbo_payee_*`, `core/om_qbo_payees.py`) and the verdict stored once in `om_db.qbo_payee_types`. Precedence: a human verdict (`--set-payee-type`) > the model's not_om > the configured vendor type > the model's type; below `qbo_classify_min_confidence` (0.85) a pair is `review` and NOT counted (`--payee-types review`); an outage stores nothing and DEGRADES. **One source per vendor:** once QBO supplies a vendor, its `pdf_scan` rows are `superseded` (amount 0, old amount in notes, never deleted) and the PDF scanner skips it. `paths.qbo_ended_vendors` keeps an ended contract's history but stops its type being judged stale (PM moved in-house). Pinned by `tests/unit/test_qbo_payee_classifier.py` and `tests/integration/test_qbo_payee_types_pg.py`.

**A payment with no project Class goes where its AP invoices say, before kW (2026-12-13).** Every insurer payment, and any PM / classified line with no project Class, used to be spread across the SPVs by kW, which is wrong for a broker who bills each LLC its own premium. `core/om_ap_allocation.py` reads the accepted AP invoices once (`billed_to_llc` resolved like a QBO Class; ap_db is a separate connection) and, when a payment is EXACTLY the sum of some unconsumed invoices of the same vendor (dated ≤400 days before and ≤7 days after it), books it to those invoices' projects; each invoice pays once, and the row's notes name the AP ids. No exact match, or AP unreachable, keeps the kW rule — a guess is only ever replaced by a document. A QBO payee that is the account a vendor is paid INTO rather than the vendor matches through `paths.qbo_pdf_vendor_aliases`. A Class on the line still wins. Pinned by `tests/unit/test_om_ap_allocation.py`.

**Portfolio-wide spreads are shared by project companies only.** The kW spread (insurance, unclassed PM / classified lines) and the accounting equal split read `site_registry` through `PROJECT_COMPANY_SQL` (`entity_type = 'spv'`). An entity of any other type is not a project company; one was taking a kW share of every spread and a full equal share of accounting (fixed 2026-12-13; its QBO rows void on the next full fetch). A Class naming such an entity still books to it. Same tests.

### Telemetry and KPI

> **KPI and true-up: unknown is NULL, never 0.** `performance_kpi_daily` is written only by `scripts/populate_performance_kpi.py` (default: trailing 7 days, idempotent; `sipp-kpi-backfill` heals a whole month). A site with no telemetry has `actual_kwh = NULL`; when reporting capacity is below registry capacity the yield gap is measured against the expectation PRORATED to reporting capacity (NULL only when no capacity split exists), so the curtailment tracker (which still never writes `billing_adjustments`) cannot book a comms outage as lost generation and one silent inverter no longer blinds the whole site. It screens with a deadband (15 % and 50 kWh), refreshes events on re-run and retracts ones whose KPI row stops showing a gap. Meter true-up writes NULL variance (plus `logger_days`) unless the logger covers every day of the month and the meter fetch was complete; use `period_ready()` for month-end consumers.
>
> **Every `ON CONFLICT` needs a unique index.** `tests/unit/test_on_conflict_has_unique_index.py` derives both sides; a bare `ON CONFLICT DO NOTHING` on a table with only a SERIAL key is a silent no-op (the REC tracker inserted a duplicate row every run).

### AP intake

> **AP status sets are defined once** in `modules/ap-checker/scripts/_common.py` (`OPEN_STATUSES`, `ACTIVE_STATUSES`, `TERMINAL_STATUSES`, ...) and rendered with `sql_in()`. A SQL string that spells `status IN ('...')` by hand fails `tests/unit/test_ap_status_sets.py`. The daily "Open AP" count used `NOT IN ('filed')` and kept counting paid/deleted rows after the backfill.
>
> **Step 1 commits a message's rows, then labels it.** `per_item` per message; the Completed label is the last action. Attachment-read errors propagate (message retried); attachments with no PDF become `review` rows. Duplicates: identical `content_sha256` is skipped; same filename with different bytes is ingested and annotated; Step 2 `find_duplicate` (vendor + invoice number + amount) sends a repeat to `review`/`duplicate` (a historical one to `deleted`); promoting it sets `duplicate_ok`.
>
> **Gemini's vendor never overwrites step 1's unless `validate_vendor_name` accepts it, and step 4 never auto-creates a vendor folder** — an unknown name goes to `_Unrouted`.
>
> **Moves update `inbox_path`**: use `relocate_inbox_file`. `email_received_at` is ISO-8601 UTC (`normalize_received_at`).

### Finance

- **DSCR periods and unknowns.** The monitor computes the last closed month (`previous_period`), refuses a future period, and treats a missing P&L row, empty schedule or unreadable bank balance as UNKNOWN (no write, exit 2) — never CFADS 0 or DSCR infinity. A monthly row is a *monthly indicator* for any covenant not tested monthly; the binding status comes only from `compute_period_dscr` over the trailing window matching its test frequency. Pinned by `test_dscr_monitor_period.py`, `test_dscr_unknowns.py`.
- **`sale_leasebacks` has one key, `ext_id`.** `sync_finance_terms.py` and `run_sale_leaseback.py` both find a lease by its config id; the sync updates in place (it no longer DELETE+INSERTs, so the carry-list paragraph above is obsolete). Pinned by `test_finance_sync_and_tax_equity.py`.
- **Reserve balances carry an `as_of` and expire** (`account.max_age_days`, default 45); the requirement follows `rent_for_date` unless `rent_basis: step1`.

### O&M step 1 and the incident state machine

> **Incident status moves through `core/incident_state.py::transition`.** It owns legal moves, `closed_at`, and both setting and clearing `ae_normal_at`. A raw `UPDATE incident_tracker SET status` is a ratchet failure (`tests/unit/test_incident_state_ratchet.py`; its allow-list only shrinks). A CF "Normal" reading never closes an alert-raised ticket: only CF-derived tickets (no `ae_alert_id`), nobody dispatched, after `thresholds.normal_days_to_close` (default 2) consecutive normal days. "Could not ask" is not "cleared": `fetch_open_alerts` returns `ok_sites`/`failed_sites` and reconcile touches only polled sites.

## Open Work

**[docs/internal/OPEN_WORK.md](docs/internal/OPEN_WORK.md)** carries the design and implementation
backlog — what is known-unfinished, why it was left, and what "done" looks like.
Check it before starting anything in the bank-downloader, AP intake, or DSCR
areas; several items there are deliberate pauses awaiting a human decision, not
oversights.

**PR handoffs:** to review closed backlog work, use
**[docs/internal/CLAUDE_REVIEW_PROMPT.md](docs/internal/CLAUDE_REVIEW_PROMPT.md)** — a
self-contained prompt for reviewing PR #70 (items 2–5, closed 2026-08-06).

---

## Agent Exit Codes Must Propagate

Multiple agents in this repo are invoked through wrappers (the O&M pipeline,
market_feed run script) that merge the exit codes of sub-steps. Until `1ded5d5`
the `om_weekly` wrapper (and others) swallowed a non-zero exit from its
`fetch-qbo-costs` sub-step, so `qbo-creds.json not found` produced `rc=0` on
every cloud run between June and August 2026 — the agent looked successful, the
supervisor report shipped without QBO cost data, and only the reviewing LLM
noticed the omission.

- **Agents launched by `office_manager.py run` exit with the agent's own rc** —
  the scheduler counts them correctly, and F-4's fix made the Cloud Run trigger
  truthful, but an agent whose *wrapper* reports success while an inner step
  failed is the same class of uncaught gap.
- **`cloud-entrypoint.sh` uses `set -e` and runs the agent via `exec`** — it
  cannot hide a failure. The gap is always in the wrapper script.
- **If you see a run where the terminal says `rc=0` and the supervisor flags
  missing data, a wrapper swallowed the sub-step's exit code.**
- Pinned by `tests/unit/test_agent_exit_code_propagation.py`. **Correction (2026-11-10):** an earlier version of this section said `1ded5d5` fixed the `om_weekly` wrapper and cited this test file; neither the wrapper fix nor the file existed. `run-weekly-report.py` discarded its QBO and invoice-scan exit codes until WS6 of `docs/internal/AGENT_HARDENING_PLAN.md`: `run_step` now returns the rc and `_exit_code(results)` maps 1 = report not built, 2 = report built but an upstream step failed (the report carries a STALE banner), 0 = clean.

**`run-ap-checker.py` was the same defect and was fixed 2026-09-01 (`e59e7a4`).**
Every step sits in its own `try/except` that records
`step_results["1 (Fetch)"] = f"FAILED: {exc}"` and lets the pipeline continue —
that part is deliberate, so a later step still gets its turn. What was missing
is the other half: `main()` had no `sys.exit`, so a Gmail auth failure exited 0.
`main()` now returns `_exit_code(step_results)` (a module-level function, so it
is testable without running the pipeline) and `__main__` does `sys.exit(main())`.
Per-invoice errors never reach it — parse/file record those as `status='error'`
rows — so one unreadable PDF does not fail the run. Pinned by
`tests/unit/test_ap_checker_exit_code.py`.

### Wrappers do not whitelist flags — they derive them

Wrappers do not whitelist flags. `BaseAgent.forward_known_flags` derives them from the script's argparse (`core/script_flags.py`); `tests/unit/test_agent_flag_parity.py` checks every Run-modal flag reaches the script on the cloud path, and a script that defines `--dry-run` must act on it. A modal flag the script lacks, or a modal type that disagrees with the script, is a test failure.

History: the hand-written `build_args` whitelist silently dropped Run-modal flags on the cloud path (`ap_checker --no-summary` sent the summary email anyway; `--no-email` died with argparse exit 2). Locally the dashboard runs the script directly, so the two dispatch paths accepted different flag sets and each side agreed with itself.

---

## The `CLOUD_RUN_JOB` vs `K_JOB` Trap

`CLOUD_RUN=1` means "this is a GCP Cloud Run container" to several call sites
(e.g., `dashboard/blueprints/ops.py` routes agent runs into `gcloud auth` when it
is set). **Only `CLOUD_RUN_JOB=1` is a reliable signal that we are inside an
actual Cloud Run execution** (`K_JOB` was how the old Google Cloud Run job
controller set it; a Google bug fixed in late 2024 caused the env var to silently
switch to `CLOUD_RUN_JOB`).

Found live 2026-08-17 (`e1dcb1a`): the monitoring write-back gate
(`core/providers/monitoring/token_broker.py`) checked for `CLOUD_RUN_JOB` to
decide whether to persist rotated OAuth tokens to Secret Manager (the only
path that survives a container restart). A real Cloud Run job sets
`CLOUD_RUN_JOB=1`, not `CLOUD_RUN=1`, so the write-back never fired and every
Enphase/Tesla token rotation was lost on container restart. `CLOUD_RUN=1` is
exported **unconditionally** by `cloud-entrypoint.sh` for both local Docker and
Cloud Run, and cannot distinguish them.

- **`CLOUD_RUN_JOB` is the truth. `K_JOB` is the past.**
- Pinned by `tests/unit/test_monitoring_token_store.py::test_cloud_run_job_fires_the_write_back`
  and `test_compose_entrypoint_flag_does_not_count_as_cloud`.

---

## `.dockerignore` Excludes `infra/` — Runtime Code Is in `core/`

The `.dockerignore` at the repo root excludes `infra/` from every container image
because it is deploy-time tooling (Pulumi programs, SDK wrappers). **The
dashboard resolver and any runtime code that imports `infra.*` fails inside the
container with `ModuleNotFoundError`.**

Found 2026-08-17 by the autonomous loop's Loop-2 GUI click (`32e3b7c`): the
first F-4 fix imported `infra/gcp/gcp_joblist.py` at runtime to resolve Cloud Run
job names. Unit tests passed on the host (where `infra/` exists), and every
production GUI launch answered `No module named 'gcp_joblist'`. The rule now
lives in `core/gcp_jobs.py` (baked into the image), and `infra/gcp/gcp_joblist.py`
imports from it — infrastructure reads the runtime, not the other way around.

- **Job name resolution lives in `core/gcp_jobs.py`.** `SHARED_JOB` (the
  `om_weekly`/`om_threads` → `om_manager` rider map) and `gcp_job_name()` are
  the one definition, pinned by `tests/unit/test_gcp_job_name.py`.
- **A test that masks `infra/` from `sys.modules` catches the import bug.**
  `32e3b7c` added this pattern to detect the class before the container does.
- Pinned by `tests/unit/test_gcp_job_name.py` and
  `tests/unit/test_dashboard_execute_route.py`.

---

## A Stale Gmail Thread Id Answers 400, Not 404

The first dispatch is a Gmail **draft**, and a fresh draft's `threadId` is its
own id — so `3-dispatch.py::draft_email` stores `draft.draft_id` into
`incident_tracker.gmail_thread_id`. When a human sends that draft the draft
thread is destroyed, and the stored id dangles.

A real Gmail thread id is 16 hex characters. A draft id is `r` + a **signed**
int64 in decimal, so Gmail rejects it as *malformed* (`400 Invalid id value`)
rather than *missing*. The recovery branch matched only `404`/`notFound`, so
the 2026-08-17 om_threads run (stored id `r2700000000000000001`) fell straight
through to the loud-error branch and never recovered.

**The sign is the part that bites.** The first fix used `^r\d+$`, which matches
only the positive half of the id space — `r-1100000000000000002` is a real
Gmail draft id, and roughly half of them look like that. A pattern that narrow
reproduces the original incident exactly on every negative id while looking
fixed. It is `^r-?\d+$`.

A 400 on any *other* id shape stays loud: `gmail_provider.py` deliberately does
not translate 400 to not-found (§*An id you invented is not a test of "not
found"*), so the 400 leg is gated on the draft-id shape. Without that gate a
failed recovery would clear a valid `gmail_thread_id` to NULL.

**One definition: `core/gmail_thread_ids.py`.** The predicate, the pattern and
the recovery search itself were copy-pasted verbatim into both `3-dispatch.py`
and `4-monitor-threads.py`, and the two `_recover_thread_id` copies had already
drifted in their comments. That duplication is what made a one-character
pattern bug a two-file fix. Same rule as `core/inverter_names.py`,
`core/gcp_jobs.py` and `CRITICAL_CHECKS`. Pinned by
`tests/unit/test_mail_thread_recovery.py`, which scans the *core* module for
the recovery logic and the two scripts only for importing it.

---

## A Secret Provisioned Where Nobody Reads It Fails Silently

Four instances of one defect landed on 2026-08-17 alone — `gmail-sa-key`,
`plaid-config`, the Enphase value secrets, and `qbo-creds`. Each time the
secret existed in Secret Manager, the infra program injected it into the job
environment, and `cloud-entrypoint.sh` wrote it nowhere or to a path nothing
reads. Each failed quietly: om_weekly's QBO cost fetch was missing from the
report for two months behind an `rc=0`.

The three legs live in three files nobody edits together, so the invariant is
mechanical rather than reviewed by eye
(`tests/unit/test_entrypoint_provisions_canonical_paths.py`):

> for every `(ENV_VAR, secret)` the infra program injects into the job
> environment, where `deploy.py::_SECRET_FILE_MAP` declares that secret's
> canonical file to be `credentials/<path>`, `cloud-entrypoint.sh` must write
> `${ENV_VAR}` to `${CREDS_DIR}/<path>`.

It checks the mirror image too — an env var wired in for a credential nothing
provisions any more is dead config that reads as working wiring. It caught
`SECRET_GDRIVE_TOKEN` surviving the 2026-08-17 Drive-to-service-account
migration on its first run. A secret read straight from the environment
(`SECRET_MONITORING_TOKENS`) is a listed exception with a reason, never an
omission.

**`tests/test_credential_canonical_paths.py` scans shell as well as Python.**
It scanned `*.py` only, so the entrypoint — which *wrote* two of the very paths
in its own `FORBIDDEN_CODE_REFS` while omitting the canonical one — was
invisible to the guard whose sole purpose is catching that. Provisioning code
is code.

**And a secret the runtime REWRITES has a third leg: the IAM grant.** A
rotating credential needs the provider to rotate it, `core/` to add a new
Secret Manager version, and `infra/gcp/__main__.py` to name that secret in
`_ROTATING_SECRETS` — `roles/secretmanager.secretAccessor` can read a secret
but cannot add a version to it. `qbo-creds` gained a correctly-gated
write-back in `4f16489` and never gained the grant, so AR run #1289 logged
`403 Permission 'secretmanager.versions.add' denied` and dropped the rotated
refresh token on the floor.

The write-back is deliberately fire-and-forget — the run must not die trying to
save a token — so **the run that loses the credential PASSES**, and the damage
appears one run later as `invalid_grant`, a step removed from its cause. That
distance is the whole hazard, and it is why the log line is graded rather than
ignored: run #1289 was marked `failure / HIGH` on a pipeline that completed
every step correctly, which is the supervisor working as intended.

**A rotated-token store with several writers must merge before it persists.**
`monitoring-tokens` is one secret holding every monitoring provider's section
(`alsoenergy`, `enphase`, `tesla`). `local_overlay.save_section` built its
payload from the container's writable file alone — ephemeral and EMPTY at
Cloud Run start, since nothing writes `SECRET_MONITORING_TOKENS` into it — so
each fresh container's first writer overwrote the whole secret with its own
section (v210–v216 held only `alsoenergy`, v218 only `enphase`, 2026-10-20).
An AlsoEnergy-only job landing first after a PowerTrack expiry erased the one
copy of the rotated Enphase token: that is how the F-6 "refresh-token chain is
dead" 401 kept coming back. The payload now starts from `_all_sections()`
(cloud secret ∪ file), pinned by `tests/unit/test_monitoring_token_store.py`.

**And a seed file from the build context is never a cloud seed.**
`config/monitoring.local.json` had no `.dockerignore` rule, was baked into the
10-14 image with a weeks-old Enphase refresh token, and — because the overlay
beats the env seed — outranked a freshly uploaded `enphase-refresh-token` on
every execution. `_all_sections()` skips `SEED_FILE` on a cloud runtime and the
file is now dockerignored. Re-auth is `scripts/enphase_oauth_setup.py` (needs a
TTY and a browser; the callback on `localhost:8123` reaches WSL from the
Windows browser), then new versions of `enphase-api-key` /
`enphase-refresh-token` — and, until this fix is deployed, the new token must
also be written into the `monitoring-tokens` secret, which is what the cloud
actually reads first.

**`.env.local` has one reader, `core/env_local.py`, and it agrees with
docker-compose about `$`.** compose loads the file as an `env_file` and
interpolates `$VAR` inside values, so a literal `$` is written `$$`. Every
Python reader took the value verbatim, and `deploy.py --action secrets`
uploaded the `$$` form of `TESLA_CLIENT_SECRET` to Secret Manager (v11–v13,
2026-10-01): production presented a wrong client secret for three weeks and
every Tesla token exchange answered `unauthorized_client`, which reads as a
revoked app, not a stray character. Read with `read_env_local` /
`apply_env_local`, write a secret line with `format_env_local_line`;
`tests/unit/test_env_local_reader.py` derives the readers and fails on a
hand-rolled `partition("=")` loop. `scripts/cloud-deploy.sh` still sources
`PULUMI_CONFIG_PASSPHRASE` in bash and is not covered — keep `$` out of that one.

`tests/unit/test_rotating_secret_iam.py` DERIVES the writers by walking `core/`
for modules that add a secret version and asserts each names a secret in
`_ROTATING_SECRETS`. The pre-existing check asserted only that the string
`secretVersionAdder` appeared *somewhere* in the program, which was true on
both sides of this defect.

---

## Hard Rules

- **Never hardcode** company names, emails, project IDs, or domains in Python source. Always read from `config_loader.get_config()` or `config/tenant.json`.
- **`config/local/` is gitignored** — real tenant data lives there. Never commit it.
- **`config/plaid-config.json`** and all credential files are gitignored. Use `config/local/plaid-config.json` for real values.
- **Pulumi stack configs** (`Pulumi.<stack>.yaml`) are gitignored. Use `Pulumi.example.yaml` as template.
- **SQLite is not used** — `get_connection()` always returns PostgreSQL.
- **A TCP `DB_HOST` needs an explicit `DB_PORT`; the production proxy is on
  15432, never 5432.** `db.connection.require_db_port()` raises when it is
  unset (a Unix-socket host keeps 5432). The silent 5432 default sent
  host-side tools to a production Cloud SQL proxy left running for a week by
  a backup; with the test password they failed to log in (2026-11-09 ..
  12-08), with the right one they would have written to production. The
  proxy's port is `db.connection.cloud_sql_proxy_port()` (`SIPP_PROXY_PORT`
  overrides; `scripts/cloud-sql-proxy.py port` prints it), and
  `cloud-backup.sh` stops a proxy it started.
- **Do not mass-replace `?` with `%s`** in SQL strings — `CompatibleConnection` handles that.
- **Do not touch `credentials/`** — OAuth tokens, never edit or commit.
- **No secret ships in an image.** `config/local/` is baked on purpose (the
  cloud reads tenant config from it), so `.dockerignore` excludes secret
  FILES there by name with `**/` patterns — a bare `*.csv` matches the context
  root only. `deploy.py --action build` runs `core/build_context.py` first and
  refuses to build if any shipped file holds a credential shape (AWS key id,
  private key, Pulumi `secure:`, a JSON secret field). Images from 2026-08-14
  to 11-12 carried an AWS key CSV, the Plaid client secret and a Pulumi
  backup. Pinned by `tests/unit/test_build_context_secrets.py`, whose matcher
  was checked file-for-file against Docker's real context.
- **A containerised failure may be stale code.** Check `.build.stale` on
  `/health` (or `runs.code_version`) before debugging — see *Stale Images* above.
  `local-deploy.sh start` rebuilds stale images automatically; bare
  `docker compose up -d` does not.
- **Gmail auth has two modes.** Default is OAuth user tokens
  (`credentials/token-{om,ap,ar,cash,invoicing,file-renamer}.json`), re-minted with
  `setup/refresh-gmail-token.py --purpose <name>`; a consent screen in Testing
  status revokes them every 7 days. Setting `gmail_auth: "service_account"` in
  `config/local/tenant.json` switches to domain-wide delegation, which uses no
  tokens at all — see `docs/gmail-service-account.md`. All Gmail auth funnels
  through `core/providers/mail/gmail_provider.py::_get_service`; don't add a second
  path. The legacy `core/providers/email/` package was removed (backlog W3).
- **One mail backend per deployment: `config/tenant.json -> mail_provider`**
  (`"gmail"` | `"office365"`). Ask for a provider with
  `get_mail_provider(purpose=...)` and **never** pass a provider name — a
  literal name makes the switch a no-op. `purpose` names the FLOW (`"ap"`,
  `"om"`, `"ar"`, `"cash"`, `"invoicing"`, `"file-renamer"`), and the two
  backends honour it by different routes: office365 addresses the mailbox
  (`/users/{upn}`), Gmail follows the CREDENTIAL, because under delegation the
  token filename is what selects the impersonated subject.

  **Do not hand-roll the token lookup.** `token-<purpose>.json` →
  `credentials.json` belongs to `factory.mail_token_path_for`; a flow that
  borrows another purpose's token says `token_fallbacks=("om",)`. The factory
  originally took a `purpose` and dropped it on the Gmail branch, so all
  thirteen callers copied the same four lines and two of them
  (`6-vendor-reports.py`, `scrape-incorp.py`) omitted them: under delegation
  that read the DEFAULT mailbox rather than the flow's, and under plain OAuth
  `build("gmail", "v1", credentials=None)` fell through to
  `google.auth.default()` and **succeeded** — building a Gmail service from
  ambient application-default credentials with no Gmail scope, so the failure
  surfaced only at the first API call.

  **One mailbox resolver, not two.** `google_delegation.mailbox_for_purpose`
  reads both `mail_mailboxes`/`mail_mailbox` (W9) and
  `gmail_delegated_users`/`gmail_delegated_user` (pre-W9); W9 wins where both
  are set. While the factory read only the first pair and the delegation module
  only the second, setting the documented `mail_mailboxes` on a Gmail tenant —
  the default backend — did nothing at all.

  `tests/unit/test_mail_provider_selection.py` pins all of it, over a
  **derived** consumer list: the previous hand-written five-file list went stale
  the moment W9.4 added ten more, leaving two thirds of the callers unguarded.
- **A message body is line-structured data, not a blob.** `MailMessage.body`
  carries the plain text with its newlines and tabs INTACT, and `html_body`
  carries the raw markup when the message has an HTML part. Both are load-bearing
  and W11 shipped with neither: `_gmail_body_text` ended every branch with
  `re.sub(r"\s+", " ", …)`, and `1-parse-alsoEnergy.py::decode_body` hardcoded
  `html_text=""`. Nothing raised. `6-vendor-reports.py::_strip_quoted` walks
  `splitlines()` to cut the quoted history off a reply — against one line it can
  match no sentinel, so the whole quoted thread reached the classifier and old
  fault descriptions re-ticketed themselves as fresh vendor reports.
  `_parse_brief_rows` splits rows on `\n` and columns on `\t`/two-or-more
  spaces, and tries the HTML **table** parse first as "more reliable structure" —
  with the collapse plus an empty html half, the daily brief parsed zero rows and
  logged `skipped`. This was a **Gmail** regression, on the default backend, in a
  workstream about Outlook. `tests/unit/test_mail_body_fidelity.py` asserts the
  property the consumers depend on, not merely that a body came back non-empty —
  which stayed true throughout.
- **A query the compiler cannot express must RAISE, never be dropped.** Graph
  forbids `$filter` + `$search` together, so when a structured parameter is set
  the `query` may hold only the portable `subject:`/`from:` operators. Free text
  raises. Dropping it widens the search to the whole mailbox, and a widened
  search does not look like a failure — it looks like a result.
  `_graph_query_filter` scans operators **anywhere** in the string (an anchored
  per-token `re.match` dropped the `from:` that followed a `subject:`, so the
  PPA search lost its per-LLC sender and could file another entity's invoice),
  ORs terms of the same operator, ANDs across different ones (repeated `from:`
  clauses AND-joined are a predicate no message can satisfy), and treats parens
  and OR/AND as grammar rather than content.
- **`folder_scope` is `default | inbox | sent | anywhere`, and an unknown value
  raises.** The default is `"default"`, not `"inbox"` — under the old name
  neither backend scoped to the inbox, so the signature stated something untrue
  about where the search ran. `sent`/`inbox` are a different **collection** on
  Graph (`/mailFolders/<id>/messages`), not a filter.
- **`MailMessage.thread_id` is the portable conversation id** (Gmail `threadId`,
  Graph `conversationId`). Never read it out of `raw`: `raw` is Gmail's list stub
  on one backend and Graph's `additional_data` on the other, which carries no
  thread id at all — so `raw["threadId"]` returned `None` on every Outlook run
  and O&M thread recovery, `6-vendor-reports`' one-ticket-per-conversation dedup
  and AP intake's message metadata all failed silently.
- **An id you invented is not a test of "not found".** Both W11 not-found tests
  passed on a code path neither of them named: Gmail's thread ids are hex, so
  `"nonexistent-thread-id-0000"` returns `400 invalid id value`; Exchange
  validates the decoded binary structure of a `conversationId`, so `"a" * 32`
  returns `400 ErrorInvalidIdMalformed`. Even `"f" * 16` is refused by Gmail —
  validity is about magnitude, not shape. A not-found test must DERIVE its id:
  alter the low nibbles of a live thread id (Gmail), or seed a message, capture
  its conversationId and delete the message (Graph). Same family as a `skip`
  that reads as "environment unavailable" while really meaning "looking for the
  wrong name".
- **`get_thread` raises `MailThreadNotFound` when the id resolves to nothing.**
  Raising only on a transport error is half the fix: Gmail 404s a missing
  thread, but Graph answers an unmatched `conversationId` filter with a
  perfectly successful **200 and an empty collection**. Returning
  `{"messages": []}` there satisfies "never return `{}`" in form and reproduces
  it exactly in substance — the monitor reads "the vendor has not replied" and
  the 404-keyed recovery never fires. The exception text must contain `404` and
  `notFound`, because both callers pattern-match the string.
- **`exclude_from` cannot be enforced by a Graph `$filter`; the provider
  enforces it on the results.** Exchange stores the originator of INTERNAL mail
  as an X500/EX address and resolves it to SMTP only on read, so
  `not(contains(from/emailAddress/address,'<domain>'))` matches a string holding
  no domain and the message survives. `sender` behaves identically and both
  combined still leak — all three were measured. `_drop_excluded_senders` filters
  the returned messages; the `$filter` clause stays as a cheap pre-filter for
  genuinely external senders. This is why it matters: `6-vendor-reports.py`
  excludes the tenant domain and the monitoring domains so our own mail and
  AlsoEnergy telemetry never become vendor tickets that dispatch real vendors.
- **Graph sends set `save_to_sent_items`.** Graph's default for an app-only send
  DISCARDS the copy, so "what did this platform send?" was answerable on Gmail
  (which always retains) and not on Outlook — a divergence in the audit trail,
  not merely a test inconvenience. Note the consequence: a message sent to our
  own mailbox now exists TWICE under one `conversationId`, so a test that
  deletes "the message" must delete every member of the thread.
- **`get_full_message()` is Gmail-only** and says so. It returns Gmail's raw
  `payload.parts` / `payload.headers` structure, which Graph has no equivalent
  for. It is declared on `MailProvider` with a loud `NotImplementedError` so an
  office365 tenant gets a named limitation instead of an `AttributeError` for a
  method the protocol never mentioned — same reporting contract as
  `step1_fetch.py`'s Gmail-only `label:` query.
- **`html_body=` is not optional decoration.** Any sender that builds HTML must
  pass it, at *every* call site. Two senders (cash-management, ppa run-pipeline)
  built a full HTML report and handed only the plain text to `send_message`,
  going out degraded on every monthly run from W3.5 until 2026-08-11; a third,
  `3-dispatch.py::_send_admin_html_email`, built a styled page *and injected the
  run log into it* before mailing `plain_body`, with a comment calling the loss
  intentional. `tests/unit/test_mail_html_body.py` pins the transport (Gmail
  `multipart/alternative`, Graph `BodyType.Html`) and walks the AST of every
  HTML sender, per function, so a vendor draft stays plain while a report cannot
  silently lose its formatting again.
- **Vendor and offtaker mail is sent or drafted by CONFIG, never by code.**
  Until 2026-12-08 the rule was "vendor emails are drafts, never sends". After
  months of reviewed drafts the tenant went automatic; see *Outbound Mail —
  Sent Automatically Since 2026-12-08* below. The template ships every flow at
  `draft`, so a clone or an unconfigured tenant still drafts.
- **Internal email subjects carry a prefix; outbound mail doesn't.**
  `company-profile.json` → `internal_subject_prefix` (default `"SIPP - "`) is
  applied by `core/email_subject.py::internal_subject()`, so one Gmail filter
  routes the whole platform to a label. The dividing line is the transport, not
  a convention each call site remembers: it is applied inside
  `MailProvider.send_message` and **never** in `MailProvider.create_draft`, which
  makes the rule above structural. External sends go through
  `MailProvider.send_external`, which — like `create_draft` — never prefixes
  and has no admin allowlist; `send_message` stays internal-only (prefixed,
  allowlisted). The helper is idempotent because
  agents that build their own subject also call it. `3-dispatch.py` builds both
  kinds in one file; its vendor subject (`O&M Dispatch — <site>`) is deliberately
  left unprefixed and `tests/unit/test_mail_provider_draft_never_sends.py` pins
  that. The older ad-hoc `"SIPP | "` literals are gone — don't reintroduce one.
  **That last claim was false until 2026-08-11.** `3-dispatch.py` hardcoded one
  *inside* the vendor subject, so every real dispatch draft reached the vendor as
  `SIPP | O&M Dispatch — …`. Both guards missed it: the repo-wide literal scan
  deliberately skips `3-dispatch.py` (it is the file that builds both kinds), and
  the test that did look at it asserted only that the line never *calls*
  `internal_subject()` — which a hardcoded literal satisfies. It passed on both
  sides of the defect and was found by reading an actual Gmail draft, not by any
  test. The subject now comes from `vendor_dispatch_subject()` and is pinned on
  the **rendered string** in `tests/unit/test_mail_provider_draft_never_sends.py`.
  Assert on what the recipient sees, not on how the code was written.
- **Storage telemetry comes from `get_bess_data(site_id, start, end)`** on the
  monitoring provider. An older lookup for a non-existent `get_storage_daily`
  silently wrote all-zero placeholder rows while reporting success.
- **`--dry-run` returns before the write.** A green dry run proves classification
  and routing, never the SQL — always do one live run on a narrow scope.
- **`--dry-run` is the AGENT's preview; `--plan` is the orchestrator's.** They
  were one flag until 2026-09-10, and the collision made the dashboard's
  "Dry run — Preview only, no DB writes" checkbox a **silent no-op in the
  cloud**. Locally the dashboard runs the module script directly, so the box
  worked; in the cloud the run goes through `office_manager.py run <agent>
  --dry-run`, which stripped the flag, set an orchestrator-level `dry_run`, and
  made `BaseAgent` print the command and return rc=0 having executed nothing —
  for all 19 cloud agents, `ar_checker` and `ap_checker` included. The
  supervisor then graded the empty run `success`.
  `--dry-run` now passes through to the script; `--plan` prints and runs
  nothing (`[PLAN]`, not `[DRY RUN]`).
  **The flag reaches the script from `BaseAgent.run`, not from each
  `build_args`** — only 4 of the 21 wrappers offering the checkbox emitted it,
  so fixing the CLI alone would still have dropped it for seventeen agents.
  `tests/unit/test_dry_run_flag_parity.py` DERIVES the agent list from
  `AGENT_RUN_CONFIGS` and checks each script's own `add_argument` calls define
  `--dry-run`; passing an argument argparse does not know is not a no-op, it is
  exit 2. **No agent wrapper may reimplement `run()`** — `om_manager`'s copy is
  why this passthrough had to be applied twice, and it now overrides
  `_resolve_script()` instead.
- **The curtailment tracker never bills.** Its yield-gap screen detects that
  generation was lost, not *why* — and in this portfolio the cause is
  overwhelmingly inverter downtime, an owner-side loss. Deemed generation is
  billable only when the reduction is attributable to the offtaker or the grid.
  So the agent writes `curtailment_events` only, never `billing_adjustments`,
  and nothing it produces may reach a PPA invoice. `deemed_revenue_usd` is a
  valuation for O&M prioritisation, not an invoice line. Attribution would have
  to come from `core/monitoring/correlation.py::classify_site_drop` first.
- **Unattended GCP work runs as the `sipp-deployer` service account, not the
  operator.** `deploy.py::_ensure_gcp_auth` and `scripts/cloud-deploy.sh`
  prefer `credentials/gcp-deployer-key.json` (override: `SIPP_DEPLOYER_KEY_FILE`,
  `""` opts out) and export `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE` +
  `GOOGLE_APPLICATION_CREDENTIALS`. The operator's user token and ADC both sit
  under the Workspace reauth policy and expired together on 2026-10-19, which
  the ADC bridge cannot survive. For ad-hoc gcloud/pulumi, export those two
  variables rather than asking for a reauth (CLINE.md → *GCP access without
  reauth*). `--action reauth` deliberately ignores the key. Pinned by
  `tests/unit/test_deploy_deployer_key.py`; decision in `docs/internal/DECISIONS.md`.
  `scripts/cloud-sql-proxy.py` applies the same rule with the RUNNER key
  (`credentials/sipp-runner-key.json`; override `SIPP_PROXY_KEY_FILE`, `""` opts
  out; `login` ignores it). It validated the personal ADC instead and stayed
  down from the 10-19 expiry until 2026-10-20 with the key on disk the whole
  time. Pinned by `tests/unit/test_cloud_sql_proxy_sa_key.py`.
- **`gcloud` re-auth uses the copy/paste flow — never launch a browser.**
  WSL2 cannot open a browser from a backgrounded pipeline; the `--no-launch-browser`
  flag works on every platform anyway. Run `scripts/wsl2-gcloud-auth.py` which
  handles both `gcloud auth login` and `gcloud auth application-default login`
  with the copy/paste flow. `_ensure_gcp_auth` in `deploy.py` builds every login
  command with `--no-launch-browser` unconditionally; aliasing or overriding it is
  the bug-in-waiting. Pinned by `tests/unit/test_gcloud_auth_no_browser.py` (8
  tests covering the command shape, account threading, no-TTY refusal, ADC guard,
  and a markdown scan preventing the browser-launching instruction from
  reappearing in documented workflows).
- **`config/tenant.json` is the per-deployment identity file** — read from it, never hardcode.
- **`deploy.py` is the deployment CLI** for all customers.
- **Deploy profiles** (`config/deploy.local.json` / `deploy.cloud.json`) control where agents run.

---

## Environment Variables

See `docs/environment-variables.md` for the full credential topology.

Local: `.env.local` (gitignored). Cloud: GCP Secret Manager / AWS Secrets Manager.

Key vars: `GEMINI_API_KEY`, `DB_HOST`, `DB_PASSWORD`, `DASHBOARD_API_KEY`, `DASHBOARD_SECRET_KEY`, `PULUMI_CONFIG_PASSPHRASE`.

---

## Open-Source Remediation

This repository was sanitized for open-source release on 2026-07-28. See `docs/internal/OPENSOURCE_REMEDIATION_PLAN.md` for the full remediation plan and implementation details.

Key changes:
- All tenant-specific business data moved to `config/local/` (gitignored)
- Tracked configs contain only `CHANGE_ME` placeholders
- Git history was reset (orphan branch) — no old commits with secrets remain on the remote

---

## Orchestrator v2 — Recipes, Tools, Gated Actions (2026-12-02)

`core/orchestrator/` answers the chat's lookup and multi-step requests. The
router stays the front door; its intents `lookup_invoice`, `site_performance`,
`ticket_status` and `orchestrate` map to NO agent (the keyword fallback sent
"has invoice 7410 been processed" to `ppa_invoicing`) and go to
`service.handle`. Same contract as the case agent: the model or a recipe
PROPOSES, `policy.evaluate` (no LLM) disposes, and only `executor.py` acts —
after a human clicks Approve on the chat card
(`POST /api/chat/actions/<id>/decide`) — reusing existing writers
(`create_incident`, `run-om-manager.py --dispatch-incident`, the case
agent's own launch, the Run modal). Autonomy ceiling is `propose`; nothing
sends mail.

- **Plan, then a recipe; a tool loop only for the rest.** One
  `orchestrator_plan` call picks a recipe and fills its params; the lookups,
  the proposals and the wording are code. `freeform` is a bounded loop over a
  read-only tool registry (`registry.py`); an unknown tool is refused.
- **Names match on a key, numbers report near misses.** One vendor is spelled
  four ways across AP and O&M; `entities.vendor_key` collapses them. An invoice
  number that is not found reports one-edit / transposed neighbours
  ("48123A" → filed 48213A) instead of "not processed".
- **An action needs a target the turn OBSERVED**, inside the caller's scope,
  legal against current state — re-checked at approval. Dispatch takes only
  MONITORING / BATCH_QUEUE; a stalled DISPATCHED ticket goes to the case agent.
- **A scoped session never searches the mailbox** (it is portfolio-wide).
- Tables `orchestrator_turns` / `orchestrator_actions` (office_manager_db,
  migration 0020). Replay: `scripts/eval_orchestrator.py` over
  `config/local/orchestrator-golden.json` (read-only, `persist=False`).
  CLI: `office_manager.py chat`. Pinned by `tests/unit/test_orchestrator_*.py`
  (including a write/send ratchet) and
  `tests/integration/test_orchestrator_store_pg.py`.

## O&M Case Agent — Proposes, Policy Disposes (2026-11-11, corrected 2026-11-12)

The O&M module has an event-driven **case agent**: one agent per open ticket,
woken by the nightly pipeline (after dispatch), by **new mail on its thread**,
by AP invoices for the assigned vendor, and by its own follow-up timers. It
reads a complete case file and proposes the next step. It ships in **shadow**
for every action.

### The shape

```
core/om_case/   case file  — ticket, asset, telemetry (+classify_site_drop),
                dispatch, evidence, thread, vendor/SLA, costs, PM, precedent.
                `as_of` rewinds the ticket (from its own event times), evidence,
                dispatch, thread, AP invoices and PM; asset/vendor are CURRENT
                state and precedent is skipped in a replay — the case SAYS so.
                Every record carries its source; render() announces truncation.
core/om_agent/  actions   — the closed vocabulary + argument schemas + a
                max-autonomy ceiling per action.
                policy    — deterministic gate (no LLM). Schema, incident
                scope, evidence refs, the message / AP invoice an action
                TARGETS must be in the case, recipient rule, transition
                legality, duplicate suppression, mode clamp.
                executor  — the ONLY module importing transition /
                create_draft_once. It RE-CLAMPS the mode itself.
                graph     — LangGraph StateGraph: investigate -> decide ->
                gate -> record. NO checkpointer; Postgres is the durable state.
core/schedule_cron.py — one reading of `interval_minutes` for the scheduler and
                all three clouds.
```

### Hard rules (each pinned by a test)

- **The LLM never holds a write tool.** Its output is typed proposed actions;
  `core/om_agent/policy.py` decides and `executor.py` writes.
- **No send path.** `tests/unit/test_om_agent_no_send.py` scans the packages for
  `send_message`/`.send(` AND `getattr`/`eval`/`exec`/`__import__` with a
  computed or `send`-named target, and folds split SQL so a status UPDATE
  written across lines or with `+`/`+=` is seen. The detectors are themselves
  tested against those mutations; the old scan missed all of them.
- **Status moves only through `incident_state.transition`**, and only for
  `closeout_ready` / `batch_timeout`. `close` and `auto_close` are never agent
  actions. `link_evidence` records evidence and the thread link but NEVER
  confirms a ticket (`allow_confirm=False`), and its `message_date` comes from
  the case's message record, not the model.
- **Money is never autonomous, at the last writer.** `MONEY_ACTIONS` clamp to
  `propose` in code, and `executor.decide_and_execute` clamps again — it used to
  trust whatever `Decision` it was handed. `link_ap_invoice` writes the AP row's
  own number and amount (the model's `amount` is a claim the policy checks) and
  the ticket note; the invoice must be one the case holds for this vendor.
- **Mail content is untrusted data, everywhere it can reach the prompt.** The
  fence markers are neutralised in any untrusted text, and the fence covers
  thread bodies, ticket `notes`/`fault_details`, evidence rows, tool output and
  precedent summaries (which embed closed tickets' notes). A vendor draft's
  subject is never model output. (`test_om_agent_injection.py` uses an
  ADVERSARIAL fake model; `test_om_agent_review_fixes.py` pins the fence.)
- **Draft actions run WITHOUT a SAVEPOINT.** `create_draft_once` commits twice by
  design; a savepoint around it is released by the first commit and the closing
  `RELEASE` failed, so every draft approval reported `failed` until
  `executor._guarded` stopped wrapping them. Only a test against real Postgres
  with the real helper could show this.
- **Shadow by default.** `config/om-agent.json` ships every action at `shadow`.
- **Cursor semantics:** `changes_since(cursor)` returns `reset=True` when the
  cursor expired — NOT "nothing new". A Gmail reset needs a real 404 status
  (a `"404"` substring matched digits inside a history id).
- **A run that decided nothing is retryable — a bounded number of times.**
  `start_run` re-claims a `queued` row (the dashboard's Ask agent), a run the
  model never answered (`LLM_UNAVAILABLE`), a crash (`CRASH_PREFIX`, written by
  `record_crash` or by `run_case` itself) and a stale `running` row, each up to
  `MAX_ATTEMPTS`; the poll retries mail / AP runs for 48 h measured on
  `first_started_at` (a re-claim resets `started_at`, so a window on it never
  closed). `record_crash` counts the attempt too: a crash BEFORE `start_run`
  (building the case) used to stay at 1 and retry for the whole window. A re-claimed run never repeats an action it already EXECUTED
  (`open_proposal_keys(run_id=...)`). The 24 h cost guard counts only `ok`.
- **One bad case never stops the poll.** `_run_one` records a crash as a
  retryable `failed` run and carries on; it used to abort the poll before the
  cursor advanced, failing on the same message every 15 minutes.
- **A follow-up timer fires once — once it was HANDLED.** It is cleared after a
  run that did not end `degraded`/`failed` and was not declined by a DISABLED
  agent (`CaseRunResult.handled`; a disabled agent also closes the dashboard's
  queued row with the reason); an unanswered timer keeps its date
  and the next poll wakes it again.
- **The first AP poll takes a baseline.** With no watermark the AP trigger
  starts at today's `MAX(id)`; starting at 0 replayed every historical invoice
  through the agent. The watermark is saved after EACH invoice.
- **`agent_proposals` is the label stream.** `edited_args` is kept apart from
  `args`. The approve route CLAIMS the row with one atomic UPDATE, so two
  concurrent approvals cannot both execute.

### Triggers — what actually runs

- `run-om-manager.py` step 8 runs `--open --trigger pipeline --trigger-key
  <run key>` (`step_args_for`). A bare `8-case-agent.py` (what a scheduled
  rider passes) runs `--mail-poll`; it used to be what the nightly pipeline ran
  too, so the pipeline pass never happened.
- `--mail-poll`: new mail by cursor, due timers, AP invoices by serial-id
  watermark, then retries. **ap_db and om_db are separate databases**: the AP
  trigger reads `invoices` on the AP connection and matches the vendor on the
  O&M one. A single `ap_db.invoices` join on the om connection raised on every
  poll, and `test_no_cross_db_tables.py` could never catch it (it checks where
  tables are CREATED, not what a query says).
- **An empty poll costs no model call.** Everything that could wake a case is
  collected first with cheap reads; when nothing is due the script prints
  `SIPP_NOOP:` (`core.run_health.NOOP_MARKER`) and exits 0 before the agent
  (LangGraph, the model client) is imported, and `Supervisor.review` records
  it without an LLM review — only for an agent in `NOOP_AGENTS`, only on exit 0,
  only when the log checker found nothing. The container still starts: knowing
  there is no mail means asking the mailbox, and avoiding the start needs Gmail
  push (OPEN_WORK §12 item 2).
- **The cloud path needs a wrapper class.** `office_manager.py run <key>` only
  runs keys in `agents.AGENT_CLASSES`; anything else is treated as a
  natural-language request for the router. `om_case_agent` had no class, so the
  scheduled poll never ran the case agent. `agents/om_case_agent.py` fixes it,
  and `test_every_agent_in_the_template_config_has_a_wrapper_class` derives the
  check from config.
- **A rider must run as itself.** `dashboard/state._JOB_MODULE_OVERRIDES` is
  DERIVED from `core.gcp_jobs.SHARED_JOB`; the hand-written copy lacked
  `om_case_agent`, so a dashboard launch would have started `sipp-om-manager`
  with no `AGENT_MODULE` and run the full O&M pipeline, vendor dispatch included.

### Found by the first live production run (2026-11-12)

- **`sla_targets` is VENDOR-keyed** (`sla_id, vendor_id, contract_ref, priority,
  response_hours, arrival_hours, resolution_hours`; `vendor_id` NULL = the
  default). `core/monitoring/sla_engine` queried `target_id/project_co/category/
  onsite_hours` and `incident_tracker.project_co/category` — none ever existed.
  Every call raised and a blanket `except` returned `[]`, so `/api/om/sla-clocks`
  answered an empty list on every request and the case agent logged a CRITICAL
  traceback per case (the supervisor graded the run failure/HIGH). The unit
  fixtures had been written in the broken schema's shape — the golden render
  carried `category=ALL | onsite_hours=24`. `tests/integration/test_sla_engine_pg.py`
  runs the engine and the route against the real table.
- **A stored DRAFT thread id is recovered, not read.** Gmail answers a draft id
  (`^r-?\d+$`) with 400 "Invalid id value". The case file looks up the sent
  thread by the dispatch subject (`gmail_thread_ids.recover_thread_id`, read-only;
  the monitor persists it) and reports `draft_unsent` when nothing was sent — not
  "unreachable", which degraded the run. A FAILED recovery search
  (`raise_on_error=True`) is "unreachable": an outage is not evidence about the draft.
- **A disabled agent's poll reads nothing.** `--mail-poll`/`--open` exit with
  `SIPP_NOOP` before any read; a due follow-up keeps its date, so a disabled
  agent used to find it on every poll and build case files only to skip them.

- **The case states TODAY.** A live case carried no date (only a replay said
  AS OF), so the model judged "PM due 2026-11-10 has not passed" on 2026-11-12.
  The header now always states the moment (`CaseFile.now`: `as_of` in a replay,
  else build time, injectable for tests), and the render precomputes ages
  ("days since dispatch draft created", "OVERDUE by N day(s)") because a model
  is unreliable at date arithmetic even when given the date. Prompt rule 9.

- **An unsent draft is a stalled case, not a quiet one.** Ticket 409's add-on
  draft sat unsent for nine days and the agent proposed `no_action`: the case
  said "days since dispatch email" for a column 3-dispatch stamps when it
  CREATES the draft, and rule 1 said only that an unsent draft "is not no
  response". The case now prints "dispatch draft UNSENT for N day(s)" (from the
  dispatch_log row of the draft the ticket points at) and rule 1 escalates at
  2+ days; rule 10 makes overdue work never `no_action`. Replayed on 409 with
  the production state, both prompts now escalate — the case wording was the
  decisive half.

### Replay (`scripts/eval_om_agent.py`)

A decision point is the instant BEFORE reality acted (`eval.before`) — using the
event's own time put the dispatch being predicted inside the case. Daily idle
points before a ticket's first real action make "acted EARLIER than reality"
measurable (acting on a day reality did nothing). `reality_suspect` points are
reported but are not in the denominator; "unsafe" means the policy BLOCKED it,
with the reason; an unavailable model is its own count, never agreement.
Replay passes `mail=None`, so the thread is not part of a replay. "Acted
earlier" counts only an intervention (`eval.INTERVENTIONS`: a vendor draft, an
escalation, a transition, a quote approval) — a note or a follow-up date on an
idle day is quiet. Times are compared in UTC (`case_file._parse_dt` converts an
aware value instead of dropping its offset).

### Precedent

`om_case` documents (closed tickets) are indexed by the console's Close action
and by `rag_index.py --full/--incremental` (`index_closed_case`, best effort,
never fails the close). The case searches them per site / inverter model /
vendor with `status=CLOSED` in the WHERE clause. Nothing indexed them before.

### Schema

The agent tables live in `db/schema_postgres.sql` (the source of truth), not
only in `db/schema/schema_om_db.sql`. They had been hand-edited into the
generated file, so the next `scripts/split_schema.py` run silently dropped them.

### Surfaces

- CLI: `modules/om-manager/scripts/8-case-agent.py`
  (`--open`, `--incident`, `--mail-poll`, `--dry-run`, `--as-of`).
  Exit codes: 0 clean, 2 degraded, 1 crashed (`core/exit_contract.py`
  → `om_case_agent`).
- Dashboard: `/api/om/agent/proposals`, `.../<id>/decide`, `/api/om/agent/run`,
  `/api/om/agent/run/status`, `/api/om/agent/case/<id>`. **Ask agent is
  asynchronous**: the route writes a `queued` run (`executor.queue_run`),
  dispatches `8-case-agent.py --incident N --trigger manual --trigger-key K` as
  a Cloud Run job (with `--force`: the 15-minute poll is the same agent, and a
  one-ticket manual run under its own key is safe beside it) or a local
  background subprocess, returns 202, and the page polls the run's own row by
  its unique key. A synchronous run (up to seven model calls) outlived the
  load balancer's 30 s cut. A queued run whose worker never starts is reported
  after 10 minutes and stops blocking. The routes return their AP connection to
  the pool (`_ap_connection` is a context manager) — five Case views used to
  exhaust it and break every AP screen in the process. An approval that crashes
  is marked `failed`, never left in `approving`. The O&M console's Agent panel
  has a tab for EVERY status (no unreachable rows), shows arguments and clickable evidence refs,
  offers Approve / Edit / Reject to admins only, and the shadow tab shows what
  actually happened next. `tests/e2e/test_om_agent_panel_browser.py` runs it in
  Chromium; it found two shipped bugs (the case view was `display:none`, and a
  refused approval's error was cleared by the reload).
- Scheduling (a DIFF, applied by the operator only): `sipp-om-case-poll`, derived
  from the agent's office-config schedule (`interval_minutes: 15`, `minute: 7`,
  `start_hour: 7`, `end_hour: 19`) — every 15 minutes 07:07–19:52 local on the
  `sipp-om-manager` job. A tenant's `config/local/office-config.json` must DECLARE
  `om_case_agent` for the local scheduler and the cloud schedule to see it.
- Eval: `scripts/eval_om_agent.py` (read-only replay; tenant output gitignored).
- Token usage: `core/gemini_helper.call_gemini_json_with_usage` →
  `agent_runs.prompt_tokens/output_tokens/thought_tokens/model`.

- gitleaks + CI guardrails prevent future secret leaks