# 02 — Pillar F: Capital, Debt, Tax Equity & Lease Finance (net-new)

The largest financial gap and what a debt-financed owner needs most. **Authoritative scope: `new_features_2.md`
§4** (F1–F6), covering the three US solar capital structures — **debt, tax-equity partnership flip, and
sale-leaseback** — plus DSCR, reserves, and lender reporting. Introduces the **new `finance_db`** (5th
database — see [00 §1](00-conventions.md#1-database-topology); DuckDB alias `finance`). Reads warehouse
`monthly_pnl` for CFADS and `cash_payments`/`cash_balances` for actuals. RBAC: `finance`.

> v2 reconciliation: v2 prose mentioned `office_manager_db` for the debt registry; per decision, **all Finance
> tables live in `finance_db`**. `fact_dscr`/`fact_tax_equity` remain warehouse facts in `office_manager_db`
> (sourced from `finance_db`), since the warehouse is the cross-DB analytics target. **F3 Sale-Leaseback is a
> net-new module** (added on top of v2's F2 tax-equity), so DSCR→F4, Reserves→F5, Packager→F6.

---

## F1 — Debt Register + Amortization Scheduler

**v2 ref:** §4 F1. **Gap:** benchmark Module 2.5 (loan administration, balances, payment schedules).
Covers true debt (term loans, revolvers, mortgages); sale-leaseback lease finance is **F3**, tax-equity is **F2**.

### Data model (`finance_db`)
```sql
CREATE TABLE IF NOT EXISTS debt_instruments (
    instrument_id     SERIAL PRIMARY KEY,
    project_co          TEXT NOT NULL,
    lender            TEXT NOT NULL,
    instrument_type   TEXT NOT NULL,         -- term_loan | revolver | mortgage | bridge
    original_principal DOUBLE PRECISION NOT NULL,
    annual_rate_pct   DOUBLE PRECISION,
    term_months       INTEGER,
    draw_date         DATE,
    first_payment_date DATE,
    payment_freq      TEXT DEFAULT 'monthly',
    amort_method      TEXT DEFAULT 'level',  -- level | bullet | custom | sculpted
    balloon_amount    DOUBLE PRECISION DEFAULT 0,
    notes             TEXT,
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    updated_at        TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS debt_schedule (
    id              SERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES debt_instruments(instrument_id),
    period_no       INTEGER NOT NULL,
    due_date        DATE NOT NULL,
    opening_balance DOUBLE PRECISION,
    principal_due   DOUBLE PRECISION,
    interest_due    DOUBLE PRECISION,
    total_debt_service DOUBLE PRECISION,
    closing_balance DOUBLE PRECISION,
    paid            BOOLEAN DEFAULT FALSE,
    paid_date       DATE,
    UNIQUE(instrument_id, period_no)
);
CREATE INDEX IF NOT EXISTS ix_debt_schedule_due ON debt_schedule(due_date);
```

### Implementation
- `core/finance/amortization.py` — generate `debt_schedule` from an instrument (level/bullet/sculpted).
  Actuals reconcile against `office_manager.cash_payments` by `(project_co, due_date)` → sets `paid`.
- Seeded from `config/debt.json` (per-tenant terms) via a one-time `scripts/seed_debt.py`.

### Dashboard — **Capital & DSCR** tab (new), "Debt" sub-tab
- `GET /api/finance/debt` — instruments + next payment + balance.
- `GET /api/finance/debt/<int:instrument_id>/schedule` — amortization rows.
- `POST /api/finance/debt` / `PUT .../<id>` — admin maintenance.
- RBAC: `finance`/`admin`.

**Effort:** M · **Depends on:** §1 (finance_db), warehouse, cash_payments. *(Wave 1.)*

---

## F2 — Tax Equity Partnership Flip Module (net-new in v2)

**v2 ref:** §4 F2. **Gap:** US project finance — debt rarely operates apart from tax-driven equity. No
benchmark module covers this at SIPP's price point; high-value differentiator.

**Build:** track Sponsor vs. Tax-Equity allocations of capital accounts, cash distributions, and tax benefits
(ITC/MACRS); forecast the **target Partnership Flip Date** from the tax-equity investor's target after-tax IRR.

### Data model (`finance_db`)
```sql
CREATE TABLE IF NOT EXISTS tax_equity_partnerships (
    partnership_id        SERIAL PRIMARY KEY,
    project_co              TEXT NOT NULL,
    structure             TEXT,             -- partnership_flip | inverted_lease
    tax_equity_investor   TEXT,
    sponsor               TEXT,
    funding_date          DATE,
    asset_basis           DOUBLE PRECISION,
    itc_pct               DOUBLE PRECISION,
    target_flip_irr_pct   DOUBLE PRECISION, -- TE investor's target after-tax IRR
    target_flip_date      DATE,             -- modeled / forecast
    pre_flip_sponsor_pct  DOUBLE PRECISION, -- cash/tax sharing pre-flip
    post_flip_sponsor_pct DOUBLE PRECISION,
    created_at            TIMESTAMPTZ DEFAULT NOW(),
    updated_at            TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS te_allocations (
    id              SERIAL PRIMARY KEY,
    partnership_id  INTEGER NOT NULL REFERENCES tax_equity_partnerships(partnership_id),
    period_year     INTEGER NOT NULL,
    period_month    INTEGER,                -- null = annual
    cash_dist_sponsor DOUBLE PRECISION,
    cash_dist_te      DOUBLE PRECISION,
    tax_income_sponsor DOUBLE PRECISION,
    tax_income_te      DOUBLE PRECISION,
    itc_allocated      DOUBLE PRECISION,
    macrs_depreciation DOUBLE PRECISION,
    UNIQUE(partnership_id, period_year, period_month)
);

CREATE TABLE IF NOT EXISTS te_capital_accounts (
    id              SERIAL PRIMARY KEY,
    partnership_id  INTEGER NOT NULL REFERENCES tax_equity_partnerships(partnership_id),
    as_of_date      DATE NOT NULL,
    partner         TEXT NOT NULL,          -- sponsor | tax_equity
    capital_balance DOUBLE PRECISION,
    cumulative_after_tax_irr_pct DOUBLE PRECISION,
    flip_achieved   BOOLEAN DEFAULT FALSE,
    UNIQUE(partnership_id, as_of_date, partner)
);
```

### Implementation
- `core/finance/tax_equity.py` — from `te_allocations` (cash + ITC + MACRS) compute each partner's running
  capital account and the TE investor's cumulative after-tax IRR; **project `target_flip_date`** as the period
  the target IRR is reached at current/forecast performance. MACRS/ITC link to G2 (REC/ITC tracker).
- Computed by the `finance_close` agent monthly; recompute on demand.
- **Warehouse:** `fact_tax_equity(project_co, period, sponsor_irr, te_irr, flip_forecast_date, flip_achieved)`.

### Dashboard — Capital & DSCR tab, "Tax Equity / Flip" sub-tab
- `GET /api/finance/tax-equity` — partnerships + IRR-to-flip progress + forecast flip date.
- `GET /api/finance/tax-equity/<int:partnership_id>` — capital-account + allocation detail.
- `POST/PUT /api/finance/tax-equity` — maintain partnership terms.
- RBAC: `finance`/`admin`.

### Config
`config/tax-equity.json` (per-partnership structure, sharing %, target IRR, ITC/MACRS basis) + `examples/`.

**Effort:** L · **Depends on:** F1, warehouse cash flows, G2 (ITC/MACRS). *(Wave 1.)*

---

## F3 — Sale-Leaseback Financing (net-new)

**Gap:** Sale-leaseback is the third major US solar capital structure (alongside debt and tax-equity) and has
distinct lease mechanics no other pillar captures: the SPV sells the asset to a lessor and leases it back,
paying periodic rent with escalators, early-buyout options (EBO), and an end-of-term/residual decision. v1.0
only tags `cash_payments.payment_type='sale_leaseback'` for the cash side — no instrument, schedule, or options model.

### Data model (`finance_db`)
```sql
CREATE TABLE IF NOT EXISTS sale_leasebacks (
    slb_id            SERIAL PRIMARY KEY,
    project_co          TEXT NOT NULL,
    lessor            TEXT,                 -- buyer / financier (often the tax investor)
    sale_price        DOUBLE PRECISION,     -- proceeds received at sale
    sale_date         DATE,
    lease_term_months INTEGER,
    lease_type        TEXT,                 -- operating | finance  (ASC 842 classification)
    rent_frequency    TEXT DEFAULT 'monthly',
    base_rent         DOUBLE PRECISION,
    rent_escalator_pct DOUBLE PRECISION DEFAULT 0,
    escalator_anniversary TEXT,            -- MM-DD
    ebo_date          DATE,                 -- early buyout option date
    ebo_price         DOUBLE PRECISION,
    end_of_term_option TEXT,               -- fmv_purchase | fixed_purchase | renew | return
    residual_value    DOUBLE PRECISION,
    itc_passed_to_lessor BOOLEAN DEFAULT TRUE,
    notes             TEXT,
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    updated_at        TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS slb_schedule (
    id                  SERIAL PRIMARY KEY,
    slb_id              INTEGER NOT NULL REFERENCES sale_leasebacks(slb_id),
    period_no           INTEGER NOT NULL,
    due_date            DATE NOT NULL,
    rent_due            DOUBLE PRECISION,
    interest_component  DOUBLE PRECISION,   -- imputed interest (finance lease)
    principal_component DOUBLE PRECISION,
    paid                BOOLEAN DEFAULT FALSE,
    paid_date           DATE,
    UNIQUE(slb_id, period_no)
);
```

### Implementation
- `core/finance/leaseback.py` — generate `slb_schedule` (rent + escalator; impute interest/principal split for
  finance leases). Actuals reconcile against `office_manager.cash_payments` where `payment_type='sale_leaseback'`
  by `(project_co, due_date)`.
- **EBO / end-of-term dates** are surfaced as critical dates (feed G1 contracts + entity-calendar reminders).
- **DSCR integration:** lease rent is a fixed financing obligation — F4 includes `slb_schedule.rent_due` in the
  debt-service denominator (a true fixed-charge coverage), alongside `debt_schedule.total_debt_service`.
- Seeded from `config/leases.json`.

### Orchestrator
- **Analyst:** "what's the lease rent obligation for <LLC> in 2027?", "when is the EBO on the Entity2 SLB?".
- **Warehouse:** lease obligations roll into the DSCR debt-service total and the lender pack.

### Dashboard — Capital & DSCR tab, "Leases (SLB)" sub-tab
- `GET /api/finance/leasebacks` — SLBs + next rent + EBO/end-of-term countdown.
- `GET /api/finance/leasebacks/<int:slb_id>/schedule` — rent schedule.
- `POST/PUT /api/finance/leasebacks` — maintain terms.
- RBAC: `finance`/`admin`.

### Config
`config/leases.json` (per-SLB terms) + `examples/`.

**Effort:** M · **Depends on:** F1 pattern (amortization), cash_payments, G1 (option dates). *(Wave 1.)*

---

## F4 — DSCR, IRR & Debt Covenant Compliance Engine

**v2 ref:** §4 F3 (renumbered). **Gap:** benchmark Module 2.5 (native DSCR, IRR, covenant compliance). v1.0: none.

### Data model (`finance_db`)
```sql
CREATE TABLE IF NOT EXISTS covenants (
    covenant_id    SERIAL PRIMARY KEY,
    instrument_id  INTEGER REFERENCES debt_instruments(instrument_id),
    project_co       TEXT,
    metric         TEXT NOT NULL,           -- dscr | fccr | ltv | debt_yield
    operator       TEXT NOT NULL,           -- '>=','>','<='
    threshold      DOUBLE PRECISION NOT NULL,
    test_freq      TEXT DEFAULT 'quarterly',
    cure_period_days INTEGER,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS dscr_results (
    id             SERIAL PRIMARY KEY,
    project_co       TEXT NOT NULL,
    period_year    INTEGER NOT NULL,
    period_month   INTEGER,                 -- null = annual
    cfads          DOUBLE PRECISION,        -- cash flow available for debt service
    debt_service   DOUBLE PRECISION,        -- debt P&I + sale-leaseback rent (fixed charges)
    dscr           DOUBLE PRECISION,
    covenant_min   DOUBLE PRECISION,
    breach         BOOLEAN DEFAULT FALSE,
    computed_at    TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, period_year, period_month)
);
```

### Implementation
- `core/finance/dscr.py`:
  - **DSCR = CFADS / (Scheduled Principal + Scheduled Interest + Lease Rent)** per SPV and portfolio, where
    CFADS = `monthly_pnl.net_income` + non-cash adjustments − reserve contributions (build-up configurable).
    Debt service sums `debt_schedule.total_debt_service` (F1) + `slb_schedule.rent_due` (F3).
  - **IRR** — project/portfolio IRR from the cash-flow vector (`numpy_financial`).
  - **Covenants** — evaluate `covenants` vs computed metrics; set `breach`; surface cure window; **drop a
    warning task / high-risk supervisor item on projected breach** (per v2 §4 F3 "Application").
- Computed by `finance_close` agent monthly (after warehouse rebuild) → writes `dscr_results`; callable on demand.

### Orchestrator
- **Analyst:** "show DSCR by LLC for 2026", "which SPVs breach covenant?".
- **Warehouse:** materialized `fact_dscr` mirrors `dscr_results` for portfolio rollups.

### Dashboard — Capital & DSCR tab, "DSCR" sub-tab
- `GET /api/finance/dscr` — per-SPV DSCR trend + portfolio; breach badges.
- `GET /api/finance/covenants` — covenant status board (pass/at-risk/breach).
- `GET /api/finance/irr` — project/portfolio IRR.
- RBAC: `finance`/`analyst` read; covenant edits `admin`.

### Config
`config/debt.json` (CFADS build-up rules, covenant definitions per instrument).

**Effort:** L · **Depends on:** F1, F3 (lease rent), warehouse `monthly_pnl`, F5 (reserve build-up).

---

## F5 — Reserve Account (DSRA / O&M / Capital) Monitoring

**v2 ref:** §4 F4 (renumbered). **Gap:** benchmark Module 2.5 (reserve monitoring).

### Data model (`finance_db`)
```sql
CREATE TABLE IF NOT EXISTS reserve_accounts (
    reserve_id      SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    reserve_type    TEXT NOT NULL,          -- dsra | om_reserve | major_maintenance | augmentation
    required_balance DOUBLE PRECISION,
    funding_rule    TEXT,                   -- e.g. '6 months debt service'
    bank_account_ref TEXT,                  -- links to cash_balances account_number / Plaid item
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS reserve_balances (
    id            SERIAL PRIMARY KEY,
    reserve_id    INTEGER NOT NULL REFERENCES reserve_accounts(reserve_id),
    as_of_month   TEXT NOT NULL,            -- YYYY-MM
    current_balance DOUBLE PRECISION,
    required_balance DOUBLE PRECISION,
    shortfall     DOUBLE PRECISION,
    UNIQUE(reserve_id, as_of_month)
);
```

### Implementation
- `finance_close` step pulls reserve balances from `office_manager.cash_balances` (by `bank_account_ref`) or
  **Plaid** (per v2 §4 F4), computes required vs actual, **issues high-priority alerts on shortfall below
  funding floor**. Augmentation reserve links to storage B4.

### Dashboard — Capital & DSCR tab, "Reserves" sub-tab
- `GET /api/finance/reserves` — per-reserve required/current/shortfall.
- RBAC: `finance`.

**Effort:** S · **Depends on:** F1, cash_balances/Plaid, B4 (augmentation reserve).

---

## F6 — Automated Lender-Grade Financial Packager

**v2 ref:** §4 F5 (renumbered). **Gap:** benchmark Modules 1.7/2.8 (automated SPV + portfolio lender packs). v1.0: Excel + digest only.

### Data model (`office_manager_db`)
```sql
CREATE TABLE IF NOT EXISTS report_packs (
    pack_id      SERIAL PRIMARY KEY,
    scope        TEXT NOT NULL,             -- spv | portfolio
    project_co     TEXT,                      -- null for portfolio
    period       TEXT NOT NULL,             -- YYYY-Qn or YYYY-MM
    template_ref TEXT,                      -- per-lender template id
    file_path    TEXT,                      -- Drive path of generated PDF/XLSX
    status       TEXT DEFAULT 'generated',  -- generated | sent
    generated_at TIMESTAMPTZ DEFAULT NOW(),
    sent_at      TIMESTAMPTZ,
    UNIQUE(scope, project_co, period, template_ref)
);
```

### Agent / pipeline — `lender_report`
- `modules/lender-report/scripts/`: `1-collect.py` (gather DSCR, covenant status, P&L, production vs P50/P90
  (A2), reserves, cash ledger flows, lease/debt/tax-equity status from warehouse/finance), `2-render.py`
  (templated **audit-ready PDF**/XLSX via openpyxl + a PDF lib; **Gemini Pro** writes the narrative executive
  summary), `3-distribute.py` (Drive archive + Gmail draft/send per lender), `run-lender-report.py`.
- Schedule: monthly 9 AM (quarterly packs on quarter close). `cloud_run: true`. Triggers: `lender report`, `investor report`, `dscr report`.

### Dashboard — Capital & DSCR tab, "Reports" sub-tab
- `GET /api/finance/report-packs` — list + download links.
- `POST /api/finance/report-packs` — generate for {scope, period, template}.
- RBAC: `finance`/`admin`.

### Config
`config/lender-templates/` (per-lender layout + recipients) + `examples/`.

**Effort:** M · **Depends on:** F4, F5, A2 (P50/P90), warehouse. Feeds G5 (investor portal, superset).
