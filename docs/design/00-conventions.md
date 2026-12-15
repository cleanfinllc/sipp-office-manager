# 00 — Shared Conventions

Patterns every module spec in this set assumes. Defined once here so the pillar files stay concrete.

---

## 1. Database Topology

v1.0 ships four Cloud SQL (Postgres 15) databases. This design adds **one new database, `finance_db`**,
for capital-structure data that doesn't belong with operations. Everything else extends existing DBs.

| DuckDB alias | Database | Owns (new tables in **bold**) |
|---|---|---|
| `om` | `om_db` | operations: sites, inverters, **storage**, incidents, **technicians/parts/PM/SLA**, **monitoring KPIs/twin**, **ppa_rate_schedule** |
| `ar` | `ar_db` | receivables: ppa_invoices, deposits, matches |
| `ap` | `ap_db` | payables: invoices, **po_register/po_match** |
| `office_manager` | `office_manager_db` | platform: runs, RBAC, RAG, warehouse facts, **budget**, **contracts**, **claims** |
| `finance` | **`finance_db`** (NEW) | **debt_instruments, debt_schedule, tax_equity_partnerships, te_allocations, te_capital_accounts, sale_leasebacks, slb_schedule, covenants, dscr_results, reserve_accounts, reserve_balances, rec_ledger, depreciation_schedule** |

### Adding the 5th database (`finance_db`) — one-time platform work
1. `db/connection.py` — register `finance` → `finance_db` in the alias→DB map.
2. `core/data_analyst.py` — add `finance` to the DuckDB `ATTACH` list so Analyst mode can join it.
3. `migrations/finance_db/` — new Alembic tree (copy `_env_shared.py` + `env.py` pattern, `0001_baseline.py`).
4. `db/schema_postgres.sql` — add a `===== FINANCE TABLES =====` section (idempotent DDL).
5. `scripts/grant_db_access.py` — add `finance_db` to the grant loop (tables owned by `postgres`, app reads as `sipp_app`).
6. `infra/gcp/__main__.py` / `deploy.py` — add `finance_db` to the Cloud SQL database list created at provision time.
7. Cloud SQL Auth Proxy already serves all DBs on one instance — no proxy change.

---

## 2. Adding an Agent (automation pipeline)

A new scheduled/automatable capability becomes an agent — it then works in Action mode, the scheduler,
and Cloud Run Jobs for free.

1. `modules/<name>/scripts/` — numbered step scripts (`1-*.py`, `2-*.py`, …) + a `run-<name>.py` orchestrator.
2. `agents/<name>.py` — subclass the `BaseAgent` subprocess wrapper (see `agents/base_agent.py`); set `name`, `project_path`, `script`.
3. `agents/__init__.py` — add to `AGENT_CLASSES`.
4. `config/office-config.json` — registry entry:
   ```json
   "<name>": {
     "name": "<Display Name>", "project_path": "modules/<name>",
     "script": "scripts/run-<name>.py", "interpreter": "python",
     "description": "<one-paragraph>", "triggers": ["kw1","kw2"],
     "schedule": {"daily": true, "hour": 7, "description": "Daily at 7 AM"},
     "cloud_run": true, "requires_input_path": false
   }
   ```
5. If `cloud_run: true`, add a Cloud Scheduler → Cloud Run Job entry in `infra/gcp/__main__.py`.

Agents read/write Cloud SQL via `db.connection.get_connection("<alias>")` and use `core/gemini_helper.py`
for LLM calls. RAG and storage/secrets go through the existing `core/` helpers and provider factories.

---

## 3. Adding a Table

1. `db/schema_postgres.sql` — `CREATE TABLE IF NOT EXISTS` in the right DB section; match house style
   (`SERIAL PRIMARY KEY`, `TEXT`, `DOUBLE PRECISION`, `TIMESTAMPTZ DEFAULT NOW()`, `JSONB`); add indexes;
   use inline `DO $$ … $$` blocks for additive column migrations.
2. `migrations/<db>/versions/` — a new Alembic revision (don't rely on the raw DDL for upgrades).
3. New cross-DB analytics → add a `fact_*` table + populate it in `core/warehouse_builder.py` (`WAREHOUSE_TABLES`).
4. Re-run `scripts/grant_db_access.py` after any new table (deploy does this automatically).

**Standard columns:** `created_at TIMESTAMPTZ DEFAULT NOW()`, `updated_at TIMESTAMPTZ DEFAULT NOW()`,
`project_co TEXT` (join key to `om.site_registry.project_co` / `dim_llc`), `site_id INTEGER REFERENCES site_registry(site_id)` where applicable.

---

## 4. Adding a Dashboard Tab

1. `dashboard/app.py` — `@app.route("/api/<area>/...")` handlers, each wrapped in `@require_role(...)`;
   use the `with get_connection(...) as conn:` context form; cast any id from the request to `int`.
2. `dashboard/templates/dashboard.html` — a `<button class="tab-btn" data-tab="<area>" onclick="switchTab('<area>')">` in the nav, a `<section>` panel, and a `load<Area>()` fetch render (Lucide icons, Tailwind, marked.js/DOMPurify for any LLM text).
3. State-changing routes: POST/PUT/DELETE only (no state-changing GET); inputs validated server-side.

---

## 5. RBAC Roles

Existing (`dashboard_roles`): `admin`, `finance`, `field_ops`, `analyst`. This design adds:

| Role | Grants | Used by |
|---|---|---|
| `finance` (extend) | + Debt & DSCR, Budget, Reserves, REC/Tax, Billing config | F, D, E1, G3 |
| `field_tech` (NEW) | O&M work orders + mobile PWA (write own assignments only) | C5 |
| `investor` (NEW) | Read-only Investor Portal (per-SPV they're entitled to) | G5 |

Seed new roles in the `INSERT INTO dashboard_roles … ON CONFLICT DO NOTHING` block. New IAP users remain
role-less until an admin assigns; every role-change is written to `rbac_audit_log`.

---

## 6. Orchestrator Integration Points

- **Analyst mode (DuckDB):** any new table is queryable once its DB is attached — no extra work beyond §1.
- **Action mode:** new agents are routable by keyword/Gemini once registered (§2).
- **AE Live:** only extend if a capability needs *live* OEM calls (e.g. storage telemetry via PowerTrack MCP).
- **Warehouse facts:** add `fact_*` + builder logic for cross-DB reporting (DSCR, budget variance, storage).
- **RAG:** add `doc_type`s (`contract_clause`, `tariff_rule`, `claim_precedent`) via `core/vector_store.py` +
  `scripts/rag_index.py`; all retrieval stays in try/except (degrade to static prompts).

---

## 7. Non-Functional Rules (apply to every module)

- **Graceful degradation** — external/LLM/RAG failures return empty/cached, never crash the request.
- **Secrets** via the provider factory (`SECRETS_BACKEND`); never inline. Token files chmod 0600.
- **Audit** — state-changing actions write an audit row with the IAP actor email (extend the `*_triage_log` / `rbac_audit_log` pattern, or a per-area `*_audit_log`).
- **Injection guards** — cast ids to `int`; never build paths from request bodies; parameterized SQL only
  (`CompatibleConnection` handles `?`→`%s`).
- **Multi-tenant** — no business names in code; read identity from `config/tenant.json`. New per-tenant data
  goes in `config/*.json` with a `config/examples/` template: `debt.json`, `tax-equity.json`, `leases.json`,
  `tariffs.json`, `market.json`, `budget.json`, `allocation.json`, `contracts.json`, `incentives.json`,
  `monitoring.json`, `storage.json`, and `config/lender-templates/`.
- **Idempotency** — pipelines re-runnable; use `UNIQUE` natural keys + `ON CONFLICT` like existing agents.

---

## 8. Module Spec Template

Each module in the pillar files is specified as:

- **Gap closed** — benchmark module ref + `new_features.md`/§19 id.
- **Data model** — concrete `CREATE TABLE` DDL (target DB).
- **Migration** — Alembic tree + revision intent.
- **Agent / pipeline** — agent key, step scripts, schedule, `cloud_run`, triggers (if it's an agent).
- **Orchestrator** — Analyst/Action/AE-Live touchpoints; warehouse facts; RAG doc_types.
- **Dashboard** — tab, endpoints (`METHOD /path` — purpose), RBAC role.
- **Config** — files/keys.
- **Effort** (S/M/L/XL) · **Depends on**.
