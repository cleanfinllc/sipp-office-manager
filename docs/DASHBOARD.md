# Dashboard Architecture

> Audience: AI coding agents. Every claim carries a `file:line` anchor — verify against the anchor before editing, line numbers drift.
> Sanitization: no tenant identity appears here. Domains, emails, and project ids come from `config/tenant.json` / env vars at runtime.

## Summary

One Flask app (`dashboard/app.py:57`) serves a single-page dashboard (`dashboard/templates/dashboard.html`) plus a JSON API. All domain routes live in seven blueprints under `dashboard/blueprints/`, registered at import time (`dashboard/app.py:1153-1177`). Auth is a four-layer gate in one `before_request` hook (`dashboard/app.py:162-200`); RBAC is four flat roles enforced server-side by `@require_role` (`core/auth.py:322`) and mirrored client-side by `TAB_ROLES` (`dashboard/templates/dashboard.html:4616`). The Launch button runs agents as subprocesses of the dashboard container, owned by a background thread — the run popup is only a viewer (`dashboard/app.py:797-897`).

```mermaid
flowchart LR
  subgraph client [Browser / API client]
    T[SPA tabs<br/>dashboard.html]
    P[Programmatic client<br/>X-API-Key]
  end
  subgraph edge [Cloud only]
    LB[HTTPS LB + IAP<br/>infra/gcp/__main__.py:323-386]
  end
  subgraph flask [Flask app :5050 — dashboard/app.py]
    EA[_enforce_auth<br/>app.py:162]
    BP[7 blueprints<br/>admin om ap finance<br/>performance ops terms_ingest]
    SL[_stream_local worker thread<br/>app.py:797]
  end
  subgraph data [PostgreSQL]
    DBs[(office_manager / om / ar / ap / finance)]
  end
  AG[Agent subprocess<br/>modules/*/scripts/*.py]
  T --> LB --> EA
  P --> EA
  EA --> BP --> DBs
  BP -->|POST /api/execute| SL --> AG --> DBs
```

## 1. Topology

| Aspect | Local (Docker compose) | Cloud (GCP) |
|---|---|---|
| Entry | `http://127.0.0.1:5050` (`dashboard/app.py:1034` — `office-config.json → dashboard_port`, default 5050) | External HTTPS LB + IAP fronting an internal-ingress Cloud Run service (`infra/gcp/__main__.py:323-386`); domain from stack config `sipp:dashboardDomain` (`infra/gcp/__main__.py:330`), never hardcoded |
| Who serves | `gunicorn dashboard.app:app` inside the `dashboard` container; `scheduler` is a separate container | Cloud Run service `sipp-dashboard` (0–2 instances, `infra/gcp/__main__.py:264-267`); agents are Cloud Run **jobs**, not subprocesses |
| Agent execution | Subprocess of the dashboard container via `_stream_local` (`dashboard/app.py:797`) | `_trigger_cloud_run_job` REST call (`dashboard/app.py:899-935`); Azure/AWS return honest 501 (`dashboard/blueprints/ops.py:241-246`) |
| Code freshness | `core/`+`dashboard/` are **baked into the image**; only `modules/` and `config/` are bind-mounted — check `/health → build.stale` before debugging (CLAUDE.md § Stale Images) | Image per deploy |

Single-instance assumption: rate limiting uses in-memory storage unless `RATELIMIT_STORAGE_URI` is set (`dashboard/app.py:95-104`).

Blueprint registration is import-order sensitive: blueprints import shared state **from** `dashboard.app`, so registration only happens when the module is imported under its package name; running the file as `__main__` re-imports the package module to avoid a duplicate-module deadlock (`dashboard/app.py:1153-1188`).

## 2. Auth — four layers, in exact order

Global gate `_enforce_auth` (`dashboard/app.py:162-200`), checked `before_request`:

| # | Layer | Trigger | Behavior | Anchor |
|---|---|---|---|---|
| 0 | Exempt paths | `path in _EXEMPT_PATHS` | Skip all checks. Set: `/health`, `/login`, `/api/auth/login`, `/api/auth/login-local`, `/api/auth/logout`, `/login/google`, `/login/google/authorized`, `/login/google/callback` | `dashboard/app.py:147-149,165` |
| 0 | Kill switch | `DASHBOARD_REQUIRE_AUTH=0` | Auth fully off (local dev / test stack). `index()` then injects an all-roles admin user context so every tab renders | `dashboard/app.py:64,167,1014-1020`; `core/auth.py:340-341` |
| 1 | **GCP IAP header bridge** | `X-Goog-IAP-JWT-Assertion` present | Email parsed from `X-Goog-Authenticated-User-Email` (`accounts.google.com:user@…` → part after `:`), `get_or_create_iap_user()` establishes a Flask-Login session so the user pill and `@require_role` see the real identity, not implicit admin. Inactive account → 403. Lookup failure falls through to layers 3+ | `dashboard/app.py:172-186` |
| 2 | API key header | `X-API-Key == DASHBOARD_API_KEY` | Sets `flask_session["api_key_auth"]=True` | `dashboard/app.py:188-189` |
| 3 | Flask-Login session | `current_user.is_authenticated` | From Google OAuth (`dashboard/app.py:289-321`), local password (`:401-419`), or the IAP bridge | `dashboard/app.py:192-193` |
| 4 | Legacy cookie | `flask_session["authenticated"]` | Set by API-key form login | `dashboard/app.py:195-196` |
| — | Fail | none matched | `/api/*` → JSON 401; browser → redirect `/login` | `dashboard/app.py:198-200` |

**Second IAP bridge at `/login`**: `/login` is auth-exempt, so behind IAP a user would otherwise land on the fallback form despite already being Google-authenticated at the LB. `login_page()` bridges the IAP identity itself and redirects to `/`; the `error` query-param guard prevents a redirect loop for inactive accounts (`dashboard/app.py:332-342`).

### User creation semantics (`core/auth.py`)

| Path | is_active | Roles | Domain check |
|---|---|---|---|
| IAP first sight — `get_or_create_iap_user` | **TRUE** | **none** — admin must assign via User Management or `scripts/manage_users.py` | **Not applied** — IAP already authenticated at the LB (`core/auth.py:151-196`, rationale at `:155-159`) |
| Self-hosted Google OAuth — `get_or_create_user` | FALSE (pending approval) | none | `oauth_allowed_domain` (env `OAUTH_ALLOWED_DOMAIN` overrides `config/tenant.json`) applies **only here** (`core/auth.py:215-218`) |
| OAuth bootstrap exception | TRUE | `admin` | Email equals `DASHBOARD_ADMIN_EMAIL` env (`core/auth.py:220-221,250-267`) |
| Local password — `authenticate_local_user` | must already be active with `password_hash` set (created by an admin) | as assigned | n/a (`core/auth.py:282-307`) |

### RBAC

Roles are flat, not hierarchical: `admin`, `finance`, `field_ops`, `analyst` (`core/auth.py:21`). Global `admin` = platform admin (all portfolios + user management, `core/auth.py:57-59`). Phase 8 adds per-portfolio grants in `user_portfolio_roles` (`core/auth.py:101-116`).

`@require_role(*roles)` (`core/auth.py:322-369`) enforcement order: auth-disabled skip (`:340`) → API-key sessions get implicit admin but the check still runs (`:343-347`) → unauthenticated 401/redirect (`:348-351`) → a specific `?portfolio=` request requires entitlement to **that** portfolio plus a role on it (`:352-364`) → global/union role check (`:365-366`).

Admin CLI: `scripts/manage_users.py` — `list` / `assign <email> <roles…>` (auto-activates an inactive user, `scripts/manage_users.py:87-91`) / `revoke` / `activate` / `deactivate` (`:25,61,96,122`). Same operations exist as API routes in `dashboard/blueprints/admin.py:22-311`.

Hardening around the gate: secrets hard-required on Cloud Run (§5); rate limits on login endpoints (`dashboard/app.py:370,402`); CSRF explicit-validate on the login form only (`dashboard/app.py:106-113,376-383`); security headers + no-store on HTML/JSON (`dashboard/app.py:202-225`); audit events on login/logout/failure (`dashboard/app.py:390-424`).

## 3. Tabs and blueprints

Nav buttons carry `data-tab` ids (`dashboard/templates/dashboard.html:472-490`); `switchTab()` toggles panes and calls each tab's loader (`:2689-2727`). Client-side visibility comes from `TAB_ROLES` (`:4616-4631`) via `applyRbacVisibility()` (`:4662-4691`) — the Admin tab is gated separately on platform-admin/api-key (`:4667-4668`), and Run buttons on the same (`:4677-4679`). Client gating is cosmetic; the server-side `@require_role` on every route is the enforcement.

| data-tab | Roles (client) | Blueprint | Key routes (anchor) | DB (connection key → tables) |
|---|---|---|---|---|
| `overview` | all four | ops, admin | `/api/agents` (`ops.py:50`), `/api/runs` (`:31`), `/api/execute/<key>` (`:217`), `/api/chat` (`:85`), `/api/stats` (`admin.py:240`), `/api/system` (`:214`) | office_manager → `runs`, `routing_log` |
| `om-console` | admin, field_ops | om | `/api/om/incidents` (`om.py:23`), `/api/om/dispatch` POST (`:87`), `/api/om/vendors` (`:507`) | om → `incident_tracker`, `vendor_contacts` |
| `om-field` | admin, field_ops | om | `/api/om/sla` (`:525`), `/technicians` (`:564`), `/parts` (`:613`), `/warranties` (`:654`), `/pm` (`:694`), `/work-orders` (`:718`), `/tariffs` (`:776`), `/alert-quality` (`:971`) | om → `sla_targets`, `technicians`, `parts_inventory`, `equipment_warranty`, `pm_schedule`, `pm_work_orders`, `tariff_schedule`, `alert_correlation_log` |
| `performance` | all four | performance, om | `/api/performance/kpis` (`performance.py:28`), `/underperformers` (`:101`), `/expected-vs-actual` (`:14`); `/api/monitoring/pr` (`om.py:821`), `/correlations` (`:866`), `/kpi` (`:1049`) | om → `performance_kpi_daily`, `cf_daily_summary`, `site_registry`, `performance_baseline` |
| `inverters` | admin, field_ops, analyst | om | `/api/inverters` (`om.py:151`), `/api/geo-clusters` (`:342`) | om → `inverter_registry`, `site_registry` |
| `storage` | admin, finance, analyst | om | `/api/storage/registry` (`:415`), `/daily` (`:429`), `/size` POST (`:451`), `/scenarios` (`:470,484`), `/dispatch/<id>` (`:761`) | om → `storage_registry`, `bess_daily_summary` |
| `ar-tools` | admin, finance, analyst | finance | `/api/ar/aging` (`finance.py:121`) | ar → `ppa_invoices`, `bank_deposits`, `ar_matches` |
| `ap-tools` | admin, finance | ap | `/api/ap/invoices` (`ap.py:29`), `/approve` (`:89`), `/review-queue` (`:208`), `/inbox-triage` (`:347`, 5-min cache `app.py:978-987`), `/inbox-import` (`:456`), `/vendor-map` (`:714,730`), `/po-register` (`:913`), `/match-status` (`:952`) | ap → `invoices`; Drive folders for triage |
| `cash-mgmt` | admin, finance, analyst | finance | `/api/cash/report` (`finance.py:240`) | ar/om + module JSON outputs |
| `billing` | admin, finance | finance | `/api/billing/rates` (`:509,543`), `/adjustments` (`:569`), `/curtailment` (`:606`), `/true-up` (`:632`) | om → `ppa_rate_schedule`, `billing_adjustments`, `curtailment_events`, `meter_trueup` |
| `finance` (Capital & Finance) | admin, finance | finance, terms_ingest | `/api/terms/<llc>` (`:23`), `/finance/debt` (`:331`), `/dscr` (`:363`), `/tax-equity` (`:378`), `/leases` (`:432`), `/reserves` (`:448`), `/covenants` (`:497`), `/budget` (`:680,737`), `/depreciation` (`:985`), `/report-packs` (`:1004,101`), `/market/prices` (`:1018`); Asset Terms ingestion `/api/terms/ingest/*` (`terms_ingest.py:75-251`) | finance → `debt_instruments`, `dscr_results`, `reserve_accounts`, `depreciation_schedule`, `sale_leasebacks`; office_manager → `budget`, `fact_budget_variance`; om → rate/guarantee tables |
| `contracts` | admin, finance | finance | `/api/contracts` CRUD (`finance.py:793-878`) | office_manager → `contracts` |
| `entity-calendar` | admin, finance, analyst | ops | `/api/entity-calendar` (`ops.py:264`) | office_manager |
| `infra-check` | admin | ops | `/api/infra-check` (`ops.py:294`) — reads the one `CRITICAL_CHECKS` set from `core/infra_checks.py` (do not fork a copy; CLAUDE.md § infra_check) | office_manager |
| `admin` | platform admin / api-key only | admin, ops | `/api/admin/users` CRUD (`admin.py:22-211`), `/portfolio-roles` (`:282,300`), `/api/system/jobs` (`:231`), `/api/portfolios` (`:245` — reads via `config_loader.get_config()`, PR #87), `/api/runs/delete/<id>` (`ops.py:42`) | office_manager → `dashboard_users`, `dashboard_roles`, `dashboard_user_roles`, `user_portfolio_roles` |

Agent status matrix groups `cash_management` and `bank_downloader` under **Local Services** (`dashboard/templates/dashboard.html:1913`) because they need a local interactive runtime (`cloud_run: false`); `file_renamer` left the group on 2026-09-09 (it reads Drive and needs nothing local, so it now sits in **Platform**, `:1895`), and `bess_sizing` is also `cloud_run: false` but stays in Capital Finance — grouping pinned by `tests/unit/test_agent_run_configs.py`.

### The wrapped-response loader contract (PR #85 lesson)

Every sub-tab loader in `dashboard.html` checks a **wrapped key** before rendering — e.g. `d.sla_policies` (`dashboard/templates/dashboard.html:5483`), `d.rates` (`:5782`) — falling back to its "No …" empty state when the key is missing. An endpoint that returns a **bare JSON array** makes `d.<key>` `undefined`, so the tab renders empty **forever, with no error**, regardless of DB rows. That was the PR #85 defect across O&M Field / Billing / Finance / Performance, plus two endpoints reading phantom tables that 500'd (`docs/internal/CLAUDE_REVIEW_PROMPT_dashboard-empty-tabs.md:32`).

Rule: a new list endpoint consumed by a tab must return `{"<key>": [...]}` where `<key>` matches the loader's check, and the pair must be added to the contract lists in `tests/integration/test_api_v2.py` (`SEEDED_NONEMPTY:156`, `WRAPPED_SEEDED_NONEMPTY:169`, `SMOKE_ONLY:183`, `WRAPPED_SMOKE:196`). Full endpoint-by-endpoint contract: `docs/internal/CLAUDE_REVIEW_PROMPT_dashboard-empty-tabs.md:34-66`.

## 4. Run execution — the popup is a viewer, not the run

`POST /api/execute/<agent_key>` (`dashboard/blueprints/ops.py:217`, `@require_role("admin")`):

1. Validate `agent_key` against `AGENT_RUN_CONFIGS` (`dashboard/app.py:484-636`) and compile flags to CLI args with strict per-type regexes (`_flags_to_cli_args`, `dashboard/app.py:763-795`). A malformed config returns JSON 500, not HTML — an HTML 500 used to read as an empty SSE stream and report "Completed ✓" (`ops.py:231-236`).
2. Cloud dispatch: GCP → `_trigger_cloud_run_job` (`dashboard/app.py:899-935`, with `AGENT_MODULE` overrides for shared images `:474-477`); Azure/AWS → 501 (`ops.py:241-246`).
3. Local: SSE response streaming `_stream_local` (`ops.py:258-263`).

`_stream_local` (`dashboard/app.py:797-897`) invariants:

| Invariant | Mechanism | Anchor |
|---|---|---|
| The **worker thread owns the subprocess**; the SSE generator only tails an unbounded queue | `_worker` runs Popen start-to-finish; generator loops on `lines.get()` | `app.py:829-892` |
| Closing the popup / backdrop click / page reload cancels the HTTP stream, **never the agent** | `GeneratorExit` only logs and re-raises; no `proc.kill()` on disconnect (run #943 was SIGKILLed mid-write by the old inline design) | `app.py:894-897`; pinned by `tests/unit/test_run_streaming.py:72` |
| ANSI colour stripped **once**, covering popup + stored `runs.stdout` + supervisor prompt | `strip_ansi(line)` in the read loop (structlog colours unconditionally off a TTY — CLAUDE.md § Console Logs) | `app.py:861-867`; `core/logging_config.py` |
| Run always recorded with its **real** rc, then supervisor-reviewed | `_finish` → `history.finish_run` + `Supervisor.review` in the worker's `finally` | `app.py:832-848,879`; `tests/unit/test_run_streaming.py:88,100` |
| **No `can_proceed` gating here** — `/api/execute` runs ONE agent; the supervisor REVIEWS the finished run but never blocks/queues anything. `can_proceed` chaining applies only to the CLI multi-agent/monthly path (`office_manager.py cmd_monthly`) | `core/supervisor.py:142`; `office_manager.py` |
| Orphaned `running` rows reaped at startup, age-thresholded (other processes create running rows too) | `history.reap_orphaned_runs()` | `app.py:450-453` |

X11: the Launch button makes agents **subprocesses of the dashboard container**, so headed agents (`bank_downloader` MFA browser) need the host X socket mounted on the *dashboard* service, not just the scheduler (`docker-compose.yml:91-108`); `scripts/local-deploy.sh` writes `X11_SOCKET_DIR`/`DISPLAY` into `.env`. "Is a human here?" is decided by `SIPP_UNATTENDED`/display, never `stdin.isatty()` (CLAUDE.md § Local Services).

## 5. Cloud specifics

| Concern | Behavior | Anchor |
|---|---|---|
| `/health` contract | `{status, db, timestamp, version, build}` — 200 iff DB reachable, else 503. `build.stale` is true **only when both SHAs are known and differ** (`false` never means "couldn't tell"); a dirty tree is treated as unverifiable. First move on any container failure: check `build.stale`, not the code | `dashboard/app.py:641-675`; `core/build_info.py`; CLAUDE.md § Stale Images |
| Secrets hard-required | On Cloud Run (`K_SERVICE`/`CLOUD_PLATFORM` set) a missing `DASHBOARD_SECRET_KEY` or `DASHBOARD_API_KEY` **raises at import** — no silently-generated ephemeral keys in production; locally they are generated with a printed warning | `dashboard/app.py:68-86` |
| Cold-start migrate | Dashboard container (only — `AGENT_MODULE` unset) runs `scripts/db_migrate.py upgrade head` on every cold start; migrations authenticate as `DB_DDL_USER` (postgres), because `sipp_app` doesn't own the tables and owner DDL fails and **rolls back silently**. Azure/AWS skip this — their `sipp-db-bootstrap` owns migrations and the dashboard container has no DDL credential | `scripts/cloud-entrypoint.sh:185-207`; `infra/gcp/__main__.py:308-315`; `tests/unit/test_migration_stamp_ddl_role.py` |
| Memory: **1Gi, not 512Mi** | `/api/chat` (Gemini orchestrator + LangGraph) OOMed the 512Mi container and Cloud Run answered 503 — measured 2026-08-14 by the cloud suite. Do not "optimize" this back down | `infra/gcp/__main__.py:274-277` |
| IAP wiring | Internal-ingress Cloud Run behind external HTTPS LB with `iap.enabled=True`; access via `roles/iap.httpsResourceAccessor` IAM grants; domain from stack config | `infra/gcp/__main__.py:323-386` |
| Live verification | `tests/test_cloud_deploy.py` — API checks (`:237`), Playwright tab-walk clicking every `[data-tab]` (`:333-457`, `_switch_tab :367`), agent execution, infra. Runs automatically under `DEPLOY_PROFILE=cloud` (then a missing service is a FAILURE); skips on `local` profiles. Deliberately ignores `DASHBOARD_URL` so the cloud suite can't be pointed at the local dashboard for a false green | `tests/test_cloud_deploy.py:334-457`; `tests/capabilities.py` |

## 6. Invariants and where to change what

### Invariants (each is pinned — breaking the pin is the regression)

| Invariant | Test / guard |
|---|---|
| Viewer disconnect never kills the agent; rc recorded is the agent's own | `tests/unit/test_run_streaming.py:72,100` |
| Full stream ends `[DONE]`; supervisor review runs | `tests/unit/test_run_streaming.py:88` |
| Wrapped-response shape per endpoint (`{key: [...]}`) | `tests/integration/test_api_v2.py:156-217` |
| Local Services grouping keyed on `cloud_run`, not hand-listed | `tests/unit/test_agent_run_configs.py` |
| No source opens `config/*.json` directly (placeholder-data bug class) | `tests/unit/test_config_path_resolution.py` — scans `dashboard/` too |
| Agent + dashboard read ONE `CRITICAL_CHECKS` set | `tests/unit/test_infra_check_exit_contract.py` |
| `tests/test_api_endpoints.py` conventions: check bodies must `skip("reason")` (raises `_Skip`, `:119-139`), **never** early-return (counted as a false pass); the two auth skips are deterministic under `DASHBOARD_REQUIRE_AUTH=0`, four are data-dependent — legitimate skip count is 2–6, anything outside the table in CLAUDE.md § Testing is a regression | `tests/test_api_endpoints.py:119-139` |
| `/api/ap/inbox-triage` times out on the FIRST call after a rebuild (cold Drive walk) — re-run before calling it a failure | CLAUDE.md § Testing |
| DDL runs as `DB_DDL_USER`, never `sipp_app` | `tests/unit/test_migration_stamp_ddl_role.py` |
| Tracked configs stay sanitized (this doc included) | `tests/test_no_business_data_in_configs.py`, gitleaks CI |

### Where to change what

| Task | Touch | Do NOT |
|---|---|---|
| Add a tab | Nav button with `data-tab` (`dashboard.html:472-490`); pane `#tab-<name>` + loader wired in `switchTab` (`:2689`); role list in `TAB_ROLES` (`:4616`); title in `TAB_TITLES` (`:2677`); tab-walk entry in `tests/test_cloud_deploy.py:333+` | Don't rely on `TAB_ROLES` alone — every backing route needs `@require_role` |
| Add an API route for a tab | Route in the owning blueprint with `@require_role(...)`; return `{"<key>": [...]}` matching the loader's key check; portfolio scope via `dashboard/scope.py` helpers where rows carry `project_co`; add to `tests/integration/test_api_v2.py` contract lists | Don't return a bare array (silent empty tab); don't query a table without DDL in `db/` (phantom-table 500, PR #85) |
| Add a blueprint | `dashboard/blueprints/<name>.py` defining `<name>_bp`; import + register in `_register_domain_blueprints` (`dashboard/app.py:1153-1173`) | Don't register at module top-level of `app.py` executing as `__main__` (`:1157-1162`) |
| Add a role | `VALID_ROLES` in `core/auth.py:21` **and** `scripts/manage_users.py:25`; seed row in `dashboard_roles` (migration); `TAB_ROLES` entries; `@require_role` lists on the routes it opens | Don't invent hierarchy — roles are flat; platform-admin is just global `admin` |
| Add a runnable agent | `AGENT_RUN_CONFIGS` entry (`dashboard/app.py:484`); Cloud Run job name in `_CLOUD_RUN_JOB_NAMES` (`:459`) if it runs in cloud | Don't loosen `_flags_to_cli_args` regexes (`:763`) — they are the injection guard |
| Change auth behavior | `_enforce_auth` (`app.py:162`) + the `/login` IAP bridge (`:332`) together — they must agree | Don't add exempt paths casually; don't make IAP users role-bearing on creation (`core/auth.py:155-159`) |
