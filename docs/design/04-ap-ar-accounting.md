# 04 — Pillar E: AP/AR & Accounting Depth

Adds budgeting, PO matching + payment execution, and labor capture on top of the existing AR checker and
AP checker. Budget lives in **`office_manager_db`**; PO data extends **`ap_db`**. Conventions: [00](00-conventions.md).

---

## E1 — Budget vs. Actual + Multi-SPV Cost Allocation

**Gap closed:** benchmark Modules 2.4/2.7 (budget management, SPV cost association); `new_features.md` E1. v1.0: none.

### Data model (`office_manager_db`)
```sql
CREATE TABLE IF NOT EXISTS budget (
    id            SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL,
    budget_year   INTEGER NOT NULL,
    line_item     TEXT NOT NULL,            -- om | insurance | admin | property_tax | major_maint | debt_service
    period_month  INTEGER,                  -- null = annual
    amount        DOUBLE PRECISION NOT NULL,
    notes         TEXT,
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, budget_year, line_item, period_month)
);

CREATE TABLE IF NOT EXISTS cost_allocation_rules (
    rule_id       SERIAL PRIMARY KEY,
    source_cost_type TEXT NOT NULL,         -- shared admin / portfolio insurance / mgmt fee
    method        TEXT NOT NULL,            -- by_kw | by_site_count | by_revenue | fixed_pct
    weights       JSONB,                    -- {project_co: pct} when method=fixed_pct
    active        BOOLEAN DEFAULT TRUE,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
```

### Implementation
- `core/finance/allocation.py` — spread shared O&M/admin costs across SPVs by rule (kW from `dim_llc`,
  site count, revenue share, or fixed %). Runs in `warehouse_builder` so allocated costs land in
  `fact_om_costs`/`fact_ap_invoices` per SPV.
- **Warehouse:** `fact_budget_variance(project_co, year, month, line_item, budget, actual, variance, variance_pct)`.

### Orchestrator
- **Analyst:** "which LLCs are over O&M budget YTD?" via `fact_budget_variance`.

### Dashboard — **Budget** tab (new) or Cash Mgmt sub-tab
- `GET /api/finance/budget?year=` — budget vs actual matrix, variance heat.
- `POST /api/finance/budget` / `PUT` — maintain budgets.
- `GET/POST /api/finance/allocation-rules` — manage allocation rules.
- RBAC: `finance`/`admin`; `analyst` read.

### Config
`config/budget.json` (annual seed), `config/allocation.json` (rules) + `examples/`.

**Effort:** M · **Depends on:** warehouse, `dim_llc`. *(Wave 2.)*

---

## E2 — AP Three-Way PO Matching + Payment Execution

**Gap closed:** §19 #5 (PO captured but not matched; drafts tasks but doesn't pay).

### Data model (`ap_db`)
```sql
CREATE TABLE IF NOT EXISTS po_register (
    po_id         SERIAL PRIMARY KEY,
    po_number     TEXT NOT NULL UNIQUE,
    vendor_name   TEXT,
    project_co      TEXT,
    po_date       DATE,
    amount        DOUBLE PRECISION,
    status        TEXT DEFAULT 'open',      -- open | partial | closed
    notes         TEXT,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS po_match (
    id            SERIAL PRIMARY KEY,
    invoice_id    INTEGER NOT NULL REFERENCES invoices(id),
    po_id         INTEGER REFERENCES po_register(po_id),
    receipt_ref   TEXT,                     -- goods/service receipt evidence
    match_status  TEXT NOT NULL,            -- matched | qty_variance | price_variance | no_po
    variance_usd  DOUBLE PRECISION,
    matched_at    TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(invoice_id)
);

CREATE TABLE IF NOT EXISTS payment_runs (
    payment_id    SERIAL PRIMARY KEY,
    invoice_id    INTEGER NOT NULL REFERENCES invoices(id),
    method        TEXT,                     -- qbo_bill_payment | ach | check
    external_ref  TEXT,                     -- QBO payment id
    amount        DOUBLE PRECISION,
    status        TEXT DEFAULT 'queued',    -- queued | sent | cleared | failed
    executed_at   TIMESTAMPTZ,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
```

### Implementation
- Extend `ap_checker`: a `step5_match.py` matches parsed invoice ↔ `po_register` ↔ receipt (3-way); the
  approval task gate stays. On approval, `step6_pay.py` writes back a QBO bill payment (via the QBO client
  already used by AR) and records `payment_runs`. **Start with QBO write-back; ACH/check are integrations.**
- Audit each payment to `ap_triage_log`-style table with IAP actor.

### Dashboard — AP Tools additions
- `GET /api/ap/po-register` / `POST` — maintain POs.
- `GET /api/ap/match-status` — invoices with match state + variance.
- `POST /api/ap/pay` — execute approved payment (admin/finance only; confirms outward action).
- RBAC: `finance`/`admin`.

### Config
`config/ap-config.json` extension (payment method defaults, variance tolerances).

**Effort:** L · **Depends on:** AP checker, QBO integration. *(Wave 5.)*

---

## E3 — Timesheet / Labor Cost Capture  *(superset — deferred, not in v2 core)*

**Origin:** original design set (not in `new_features_2.md`). **Gap closed:** benchmark Module 2.4 timesheet integration. (Lower leverage for a small owner — defer.)

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS labor_entries (
    id            SERIAL PRIMARY KEY,
    technician    TEXT,
    project_co      TEXT,
    site_id       INTEGER REFERENCES site_registry(site_id),
    work_order_ref INTEGER,                 -- incident_id / PM id
    entry_date    DATE NOT NULL,
    hours         DOUBLE PRECISION,
    rate_per_hour DOUBLE PRECISION,
    cost_usd      DOUBLE PRECISION,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
```

### Implementation
- Captured via the field mobile PWA (C5) or a simple form; flows into `fact_om_costs` and E1 budget actuals.

### Dashboard
- `GET/POST /api/om/labor` — log/list labor; RBAC `field_ops`/`field_tech`.

**Effort:** S · **Depends on:** C5, E1. *(Wave 5.)*
