# Configuration Reference

All configuration lives in `config/`. Files are plain JSON. Storage and database backends
are selected by `config/storage.json` and environment variables.

---

## How config resolution works

Every file below is resolved **local-first** by `core/config_loader.py`:

```
1. config/local/<name>.json   ← real tenant data (gitignored, never committed)
2. config/<name>.json          ← tracked template, CHANGE_ME placeholders only
3. {} + warning                ← neither exists
```

Local **replaces** the template — the two are not merged. Adding a key to the tracked
template does nothing for a deployment that has a local copy; add it to
`config/local/` as well.

Never open a config path directly. `ROOT / "config" / "entities.json"` returns
placeholder data with no error:

| Need | Use |
|---|---|
| Parsed dict | `config_loader.get_config("entities")` |
| A `Path` | `config_loader.config_path("entities.json")` |
| A `modules/*` file | `config_loader.module_config_path("om-manager", "om-config.json")` |

Module configs resolve `config/local/modules/<module>/<file>` first, then the in-module
path.

> `config/` is mounted **read-only** in Docker. Anything rewritten at runtime lives under
> `credentials/` — see [DEPLOYMENT.md](DEPLOYMENT.md).

---

## config/tenant.json

**Per-deployment identity.** This file is the single source of truth for everything
company-specific. A new customer copies it and fills in their values — no Python
source changes required.

| Field | Type | Description |
|---|---|---|
| `tenant_id` | string | Short slug for this deployment (e.g., `"your-tenant"`) |
| `company_name` | string | Full legal company name |
| `company_short` | string | Short name for logs and labels |
| `oauth_allowed_domain` | string | Google domain allowed to log into the dashboard (e.g., `"yourdomain.com"`) |
| `admin_email` | string | Primary operator email; used in agent email templates |
| `gcp_project_id` | string | GCP project ID (e.g., `"your-gcp-project-id"`) |
| `gcp_region` | string | GCP region (default `"us-central1"`) |
| `gdrive_base_folder` | string | Google Drive root folder name (e.g., `"Your Company"`) |
| `gdrive_base_folder_id` | string | Google Drive folder ID (recommended for shared drives) |
| `tesla_partner_domain` | string | Domain registered with Tesla Fleet that serves the partner public key (e.g., `"keys.yourdomain.com"`). `infra_check` verifies the key is still hosted there; empty = not checked. `TESLA_PARTNER_DOMAIN` overrides. |
| `gmail_auth` | string | `"oauth"` (default) or `"service_account"` — see below |
| `gmail_delegated_user` | string | Mailbox the service account impersonates |
| `gmail_delegated_users` | object | Per-purpose overrides: `{"ar": "billing@…"}` |
| `drive_auth` | string | Pins Drive independently; defaults to `gmail_auth` |

**How it is used:**
- `core/auth.py` reads `oauth_allowed_domain` when `OAUTH_ALLOWED_DOMAIN` env var is not set
- `core/providers/storage/factory.py` reads `gdrive_base_folder` and `gdrive_base_folder_id` when not overridden by env vars
- `config_loader.get_config("tenant")` returns this dict for any code that needs deployment identity
- `core/google_delegation.py` reads `gmail_auth` / `drive_auth` to choose between OAuth
  user tokens and service-account impersonation

**Auth mode.** `gmail_auth: "service_account"` removes refresh tokens from the Gmail and
Drive paths entirely — nothing expires on a 7-day timer and nothing is revoked by a
password change. It needs Google Workspace and a super-admin authorization; setup is in
[gmail-service-account.md](gmail-service-account.md). Mailbox resolution order:
`gmail_delegated_users[purpose]` → `GMAIL_DELEGATED_USER` → `gmail_delegated_user` →
company-profile `gmail.from_email` → `admin_email`.

---

---

## config/company-profile.json

Identity and branding for all outbound communication (emails, invoice headers, dashboard).

| Field | Type | Description |
|---|---|---|
| `company_name` | string | Full legal company name — appears in invoice headers and email footers |
| `company_short` | string | Short name used in file names and log labels |
| `admin_email` | string | Primary operator email — default sender and notification recipient |
| `notification_email` | string | Where agent run summaries are sent (can be same as `admin_email`) |
| `website` | string | Company website URL — used in email templates |
| `timezone` | string | IANA timezone (e.g., `"America/Los_Angeles"`) — used for scheduling and timestamps |
| `fiscal_year_start_month` | int | 1–12. Month the fiscal year starts (default `1` = January) |
| `currency` | string | ISO 4217 currency code (default `"USD"`) |
| `gmail.from_email` | string | Gmail address used as the "From" address for sent emails |
| `gmail.credentials_dir` | string | Relative path to the folder containing `credentials.json` and OAuth tokens |
| `branding.primary_color` | string | Hex color for dashboard header and email accents |
| `branding.gradient_colors` | string[] | Array of 3 hex colors for the dashboard gradient background |
| `branding.logo_text` | string | Text displayed as the logo in the dashboard header |
| `qbo.redirect_uri` | string | OAuth redirect URI registered in your QuickBooks app |
| `plaid_client_user_id` | string | Stable ID passed to Plaid Link (defaults to `"sipp-office-manager"` if absent) |

---

## config/entities.json

One entry per legal entity (LLC/SPV). Used by AR checker, invoicing, cash management, and O&M reporting.

```json
{
  "entities": [{ ... }]
}
```

| Field | Type | Description |
|---|---|---|
| `id` | string | Unique key (e.g., `"entity_001"`) — referenced by `sites.json`, `banks.json`, `payment-schedule.json` |
| `legal_name` | string | Full legal name — used on invoices and in reports |
| `short_name` | string | Abbreviated name for display in tables and logs |
| `type` | string | Entity type: `"spv"` or `"llc"` |
| `payment_type` | string | `"sale_leaseback"` or `"loan"` — determines cash management treatment |
| `region` | string | US state or territory code (e.g., `"CO"`) — groups sites on the inverter matrix |
| `ppa_rate_per_kwh` | float | PPA rate in dollars per kWh — used to calculate expected monthly revenue |
| `system_kw_dc` | float | Total DC system size in kilowatts — used for $/kW-year O&M benchmarks |
| `cf_default_pct` | float \| null | Default capacity factor percentage (e.g., `29.0` for 29%). Set `null` if unknown |
| `daylight_hours_default` | float | Default average daylight hours per day used in revenue estimates |
| `invoice_name_aliases` | string[] | Name variants the AR checker uses to match PDF invoice names to this entity |
| `bank_id` | string | References a `bank.id` in `banks.json` |
| `control_account_number` | string | Last 4–6 digits of the control/reserve bank account |
| `control_account_name` | string | Display name of the control account |
| `operating_account_number` | string | Last 4–6 digits of the operating bank account |
| `operating_account_name` | string | Display name of the operating account |

---

## config/sites.json

One entry per physical solar site. Sites are children of entities.

```json
{
  "sites": [{ ... }]
}
```

| Field | Type | Description |
|---|---|---|
| `id` | string | Unique key (e.g., `"site_001"`) |
| `entity_id` | string | References an `entity.id` in `entities.json` |
| `display_name` | string | Human-readable name shown in reports and the dashboard |
| `monitoring_system_name` | string | Exact name used in AlsoEnergy alert email subjects — must match precisely |
| `system_kw_dc` | float | DC system size for this site in kW |
| `inverter_count` | int | Number of inverters at this site — used to flag partial-inverter faults |

---

## config/banks.json

Bank access configuration for the bank statement downloader and cash management.

```json
{
  "banks": [{ ... }]
}
```

| Field | Type | Description |
|---|---|---|
| `id` | string | Unique key (e.g., `"bank_1"`) — referenced by `entities.json` |
| `name` | string | Bank display name |
| `type` | string | Always `"playwright"` — browser automation login |
| `login_url` | string | URL of the bank's login page |
| `username` | string | Login username — passwords are never stored here; entered interactively |
| `account_nav_note` | string | Human-readable note for the operator on how to navigate to balances |

Passwords are intentionally omitted. The bank downloader and cash management scripts prompt interactively for passwords at run time.

---

## config/vendors.json

O&M vendor directory used by the om-manager for dispatch emails and thread monitoring.

Each entry has:

| Field | Type | Description |
|---|---|---|
| `id` | string | Unique vendor key |
| `name` | string | Vendor display name |
| `email` | string | Primary contact email for dispatch |
| `phone` | string | Phone number (informational) |
| `response_sla_hours` | int | Expected response time in hours — used to flag overdue threads |
| `specialties` | string[] | Types of work this vendor handles (e.g., `["inverter", "electrical"]`) |
| `entity_ids` | string[] | Entities this vendor services — limits dispatch routing |

---

## config/ppa-contacts.json

PPA offtaker contacts per entity — used by the invoicing module to address invoice emails.

| Field | Type | Description |
|---|---|---|
| `entity_id` | string | References `entities.json` |
| `contact_name` | string | PPA counterparty contact name |
| `contact_email` | string | Email address for invoice delivery |
| `cc_emails` | string[] | Additional CC recipients |

---

## config/payment-schedule.json

Monthly lease and loan payments due on the 25th of each month. Used by cash management to compute surplus/deficit per entity.

```json
{
  "payments": {
    "2026-05": [
      {
        "entity_id": "entity_001",
        "payment_type": "sale_leaseback",
        "amount": 24000.00,
        "payee": "BANK_A",
        "due_day": 25,
        "notes": ""
      }
    ]
  }
}
```

| Field | Type | Description |
|---|---|---|
| Key (`"YYYY-MM"`) | string | Month this schedule applies to |
| `entity_id` | string | References `entities.json` |
| `payment_type` | string | `"sale_leaseback"` or `"loan"` |
| `amount` | float | Payment amount in USD |
| `payee` | string | Payee abbreviation (e.g., `"BANK_A"`) |
| `due_day` | int | Day of month the payment is due (almost always `25`) |
| `notes` | string | Free-text note for the cash management report |

---

## modules/om-manager/om-config.json

O&M Manager configuration — independent of the orchestrator's `config/office-config.json`.
Loaded at runtime by all `modules/om-manager/scripts/*.py` scripts.

### Top-level data source switches

| Field | Type | Default | Description |
|---|---|---|---|
| `cf_data_source` | string | `"api"` | CF data origin: `"api"` = AlsoEnergy REST API (default); `"email"` = Gmail Excel attachment (fallback) |
| `alerts_data_source` | string | `"api"` | Alert data origin: `"api"` = AlsoEnergy REST API (default); `"email"` = Gmail inbox parsing (fallback) |
| `ae_credentials_file` | string | `"credentials/ae-credentials.json"` | Path to AlsoEnergy credentials JSON, relative to the repo root. Override with `AE_USERNAME`/`AE_PASSWORD` env vars. |
| `mode` | string | `"production"` | `"test"` = all emails draft + `[TEST]` prefix; `"production"` = HIGH_PRIORITY dispatch auto-sends |

### API credentials resolution order

1. `AE_USERNAME` + `AE_PASSWORD` environment variables (Cloud Run: injected from `ae-credentials` Secret Manager secret via `AE_CREDENTIALS` env var → `ae-credentials.json`)
2. `credentials/ae-credentials.json` (local development)

Token caching: `credentials/ae_token_cache.json` (refresh token stored; 3-tier: in-memory → file → password grant).

### `thresholds` section

| Field | Description |
|---|---|
| `non_working_cf_pct_max` | CF% at or below this value treated as Non-Working (default 0.5%) |
| `confirmation_days` | Days of continuous fault before dispatch action. Filters comms glitches. |
| `expected_downtime_days` | Expected repair window (default 28 days = 2 wk schedule + 2 wk return visit). Revenue-at-risk window. |
| `sun_hours_productive_cf_threshold_pct` | Minimum CF% to count an hour as productive daylight (default 1.0%). |

### Email streams (used when `*_data_source: "email"`)

| Stream key | Purpose |
|---|---|
| `ae_alerts` | Gmail label `alsoenergy-powertrack` — individual fault / resolved / reminder emails from AlsoEnergy |
| `daily_brief` | Gmail subject `"Daily Inverter Performance Brief"` — HTML table of all inverters with CF% |
| `cf_csv` | Gmail subject `"Inverter Capacity Factors -"` with `.xlsx` attachment — hourly per-inverter CF data |

---

## config/monitoring.json

Email pattern configuration for the O&M monitoring integration (AlsoEnergy).

| Field | Type | Description |
|---|---|---|
| `alsoenergy.alert_sender` | string | From address of AlsoEnergy alert emails |
| `alsoenergy.format_a_subject_prefix` | string | Subject prefix for individual fault alerts |
| `alsoenergy.format_b_subject_prefix` | string | Subject prefix for batch alert summary emails |
| `alsoenergy.daily_brief_sender` | string | From address of daily performance brief emails (leave blank if not used) |
| `alsoenergy.daily_brief_subject_prefix` | string | Subject prefix for daily brief emails |
| `alsoenergy.cf_report_subject_prefix` | string | Subject prefix for capacity factor report emails |
| `alsoenergy.cf_report_attachment_extensions` | string[] | File extensions to look for on CF report attachments |

---

## modules/ap-checker/vendor-map.json

Keyword-to-cost-type mappings used by the AP checker to classify and route incoming vendor invoices.

> **Note:** This file was previously at `config/ap-vendor-map.json` — that copy was removed (dead). The live source of truth is `modules/ap-checker/vendor-map.json`.

| Section | Description |
|---|---|
| `vendor_keywords` | Map of lowercase vendor name fragments to cost type strings. Match is substring — `"harbor"` matches `"Harbor Environmental LLC"`. |
| `cost_types` | Master list of valid cost type strings — used to validate classifications |
| `multi_folder_vendors` | Vendors that service multiple LLCs and require entity routing (handled by AP checker logic, not this map) |

To add a new vendor, add an entry under `vendor_keywords`:
```json
"acme solar services": "O&M / Service"
```

`scripts/build-vendor-map.py` settles a folder's category from generic words in
its name ("insurance", "title", "tax prep") before asking the model. A firm's
name is tenant data, so it is added in `ap-config.json`, never in the script:
```json
"folder_category_keywords": { "Insurance": ["acme mutual"], "Accounting": ["example cpa"] }
```

---

## config/storage.json

Controls where files (invoices, statements, reports, PDFs) are stored.

| Field | Type | Description |
|---|---|---|
| `backend` | string | `"gdrive"` (default), `"gcs"`, `"s3"`, or `"auto"` — selects storage provider |
| `gcs_bucket` | string \| null | GCS bucket name (used by the `gcs` backend, or `auto` on Cloud Run) |
| `paths.invoices` | string | Relative path under the Drive/bucket base for invoice PDFs |
| `paths.statements` | string | Relative path for bank statement PDFs |
| `paths.reports` | string | Relative path for Excel reports |
| `paths.pdfs` | string | Relative path for PDFs awaiting OCR renaming |
| `paths.archive` | string | Relative path for archived files |

Default is the Google Drive API (`backend: "gdrive"`). Set `backend: "gcs"` (with
`gcs_bucket`) or `backend: "s3"` (with `S3_BUCKET`) for cloud object storage. `"auto"`
resolves to GCS on Cloud Run when `GCS_BUCKET` is set, otherwise Google Drive. All path
values stay the same — they become Drive folder paths or object prefixes.

---

## config/llm.json

Google Gemini API settings used by all LLM inference in the system.

| Field | Type | Default | Description |
|---|---|---|---|
| `gemini_model` | string | `"gemini-2.5-flash"` | Gemini model name passed to the `google-genai` SDK |
| `gemini_api_key` | string | `""` | API key for Gemini. Prefer setting `GEMINI_API_KEY` env var — env var takes precedence |
| `gemini_timeout` | int | `60` | Request timeout in seconds |
| `cache_site_resolutions` | bool | `true` | Cache LLM-resolved site name lookups to avoid repeat calls on the same session |
| `max_tokens_extraction` | int | `1024` | Reserved — not enforced by the Gemini API but kept for future use |
| `max_tokens_routing` | int | `512` | Reserved — not enforced by the Gemini API but kept for future use |

Get a free API key at [aistudio.google.com](https://aistudio.google.com). In production, the key is stored in Secret Manager as `gemini-api-key` and injected as `GEMINI_API_KEY` on Cloud Run.

---

## config/office-config.json

Master orchestrator configuration — agent registry, scheduler settings, and notification defaults.

### `llm` section

| Field | Description |
|---|---|
| `provider` | Always `"gemini"` — identifies the LLM backend |
| `notes` | Documentation string — no runtime effect |

Gemini model and API key are configured in `config/llm.json`, not here.

### `agents` section

One entry per agent. The orchestrator uses these entries to resolve natural language requests and build subprocess commands.

| Field | Description |
|---|---|
| `name` | Display name |
| `project_path` | Absolute path to the agent's module directory |
| `script` | Entry point script (relative to `project_path`) |
| `interpreter` | Always `"python"` |
| `description` | Used in the dashboard and as context for LLM routing |
| `triggers` | Keyword list for fallback routing when LLM is unavailable |
| `schedule` | Cron-like schedule config (`day_of_week`, `day_of_month`, `hour`) |
| `default_args` | Default CLI arguments passed to the script |
| `requires_input_path` | If `true`, operator must provide `--path` when running |

### Other fields

| Field | Description |
|---|---|
| `schedule_enabled` | Whether the scheduler runs cron jobs (default `true`) |
| `timezone` | Scheduler timezone |
| `notifications.email` | Email for run summaries |
| `notifications.send_daily_digest` | Send a daily digest email at `digest_hour` |
| `notifications.digest_hour` | Hour of day for the daily digest (24h, local timezone) |
| `database_path` | Path to the office manager run history database (Cloud SQL `office_manager_db` in production) |
| `log_dir` | Directory for agent log files |
| `dashboard_port` | Port for the Flask dashboard (default `5050`) |

---

## config/local/modules/om-manager/ae-site-map.json

Optional alias layer for the monitoring platform. Two keys are read:

| Key | Maps | Used by |
|---|---|---|
| `site_to_llc` | monitoring site name → `project_co` | triage, dispatch site resolution |
| `invoice_project_name_map` | invoice folder fragment → `project_co` | invoice scanner |

Both are **optional overrides**, not required data. An unmatched invoice folder falls back
to its own parsed project name, so a missing file degrades to "no aliases" rather than an
error. It exists because monitoring platforms emit name variants (hyphen vs en-dash,
short forms) that no single canonical list covers.

---

## config/local/modules/om-manager/om-config.json

Thresholds that govern O&M triage and dispatch economics.

| Field | Meaning |
|---|---|
| `confirmation_days` | Days of continuous fault before any dispatch action — filters transient/comms glitches |
| `expected_downtime_days` | Repair window used as the revenue-at-risk horizon |
| `batch_timeout_days` | When a BATCH incident escalates on age alone |
| `vendor_no_reply_escalation_days` | Days of vendor silence before an escalation draft |
| `default_truck_roll_cost_usd` | Fallback truck-roll cost when no invoice history exists |
| `non_working_cf_pct_max` | CF% at or below which an inverter counts as Non-Working |

### QBO O&M costs (`fetch-qbo-costs.py`)

| Field | Meaning |
|---|---|
| `vendor_type_map` | `{vendor fragment: cost type}`. Names a vendor's type where a human knows it; for a (vendor, account) pair the classifier screens IN as O&M, the configured type wins over the model's. It never pulls in a pair the model screened OUT. |
| `cost_types` | The O&M cost taxonomy the classifier may answer with (plus `not_om`). |
| `paths.qbo_max_gap_days` | A mapped cost type whose newest payment is older than this (default 90) makes the fetch DEGRADED. |
| `paths.qbo_ended_vendors` | Vendor fragments whose contract ended (e.g. a PM vendor replaced by self-performed PM). Their history stays; their type is no longer judged stale. |
| `qbo_classify_min_confidence` | Below this (default 0.85) a model verdict goes to `review` and is not counted until a person sets it (`--set-payee-type VENDOR ACCOUNT TYPE`). |

Payments are recorded in QBO by the bank feed — the tenant pays by online bill
pay at the bank, never through QBO — so Purchases are dated when the money left.
Verdicts live in `om_db.qbo_payee_types` (`--payee-types [review|accepted]` lists them).

Economic dispatch compares `kW × daylight_hours × CF × PPA rate` over the downtime window
against truck-roll cost. **This only applies to telemetry faults** — incidents with
`origin` of `vendor_email` or `pm_scheduled` have no generation loss and are excluded from
the revenue refresh, taking priority from reported severity or schedule instead.

---

## Preventive maintenance (`pm_templates`, DB-resident)

Not a JSON file — PM lives in the database.

| Column | Meaning |
|---|---|
| `name` | Template name, used as the ticket's `fault_type` |
| `cadence_months` | Interval between visits |
| `applies_to` | Scope: empty/`all`, `region:<X>`, or a comma-separated `project_co` list |
| `checklist` | JSON array of scope items, included in the vendor email |

`applies_to` is enforced. Leaving it blank fans the template out to **every** site in the
portfolio, including ones in other regions.

`pm_schedule` is the human-facing plan (cadence, assigned vendor, `next_due`);
`pm_work_orders` is what the scheduler generates, and each work order raises a dispatch
ticket when it comes due.

---

## Vendor specialties

`vendor_contacts.specialty` is a routing key, not a label. Work categories map onto it
directly, so a value the code does not recognize means that work never routes:

`O&M/Service` · `Vegetation/Pest Control` · `Panel Washing` · `Electrical/Equipment` ·
`Monitoring/Software`

`Monitoring/Software` is also treated as a suppression list — mail from those vendors'
domains is telemetry, not a human site report, and is excluded from vendor-report intake.

