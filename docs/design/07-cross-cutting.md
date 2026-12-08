# 07 — Pillar G: Cross-Cutting Modules

Capabilities that span domains. **Authoritative scope: `new_features_2.md` §9** (G1 Contracts, G2 REC/ITC).
G3–G5 are **superset (deferred — not in v2 core)**, preserved from the original design set. Contracts/claims in
**`office_manager_db`**; REC/depreciation in **`finance_db`** (5th DB). Conventions: [00](00-conventions.md).

---

## G1 — Unified Contract & Obligation Ledger

**v2 ref:** §9 G1. **Gap:** benchmark Modules 1.5/2.5 (contract/obligation management, critical-date reminders). §19 #10.

### Data model (`office_manager_db`)
```sql
CREATE TABLE IF NOT EXISTS contracts (
    contract_id   SERIAL PRIMARY KEY,
    counterparty  TEXT NOT NULL,
    contract_type TEXT NOT NULL,            -- ppa | om | epc | lender | insurer | warranty | land_lease | interconnection
    project_co      TEXT,                     -- null = portfolio
    start_date    DATE, end_date DATE,
    key_dates     JSONB,                    -- [{label, date, reminder_days}]
    terms         JSONB,                    -- structured clauses (sla, escalator, curtailment, soh floor, ebo)
    document_ref  TEXT,                     -- Drive path
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    updated_at    TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_contracts_llc ON contracts(project_co);
```

### Implementation
- Single source of contractual truth feeding billing (D1/D2 escalators/curtailment), SLA (C1), warranty
  (C3/B4), DSCR covenants (F4), and sale-leaseback option dates (F3 EBO/end-of-term). Critical-date reminders
  reuse the **entity-calendar** pattern (draft Gmail reminders N days out) and update financial forecasting
  models. Optional Gemini clause extraction from uploaded PDFs → `terms` JSONB (RAG `doc_type='contract_clause'`).

### Dashboard — **Contracts** tab (new)
- `GET /api/contracts` / `GET /api/contracts/<id>` / `POST` / `PUT` — registry + clause view.
- `GET /api/contracts/upcoming?days=60` — obligation calendar.
- RBAC: `finance`/`admin`; `analyst` read.

### Config
`config/contracts.json` seed (or upload-driven) + `examples/`.

**Effort:** M · **Depends on:** entity-calendar pattern, RAG. *(Wave 2.)*

---

## G2 — Environmental Asset & Tax Tracker (REC / SREC / ITC / MACRS)

**v2 ref:** §9 G2. **Gap:** net-new vs. benchmark; material to solar+storage IPP economics + tax/lender reporting.

### Data model (`finance_db`)
```sql
CREATE TABLE IF NOT EXISTS rec_ledger (
    id            SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL, vintage_month TEXT,   -- YYYY-MM
    mwh_generated DOUBLE PRECISION,
    rec_type      TEXT,                     -- rec | srec
    certificates  DOUBLE PRECISION,         -- issued
    status        TEXT,                     -- pending | issued | sold | retired
    price_per_cert DOUBLE PRECISION, proceeds_usd DOUBLE PRECISION,
    registry_ref  TEXT,                     -- WREGIS / PJM-GATS id
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, vintage_month, rec_type)
);

CREATE TABLE IF NOT EXISTS depreciation_schedule (
    id            SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL, asset_basis DOUBLE PRECISION,
    method        TEXT DEFAULT 'MACRS_5yr', itc_pct DOUBLE PRECISION,
    tax_year      INTEGER, depreciation_amount DOUBLE PRECISION,
    UNIQUE(project_co, tax_year)
);
```

### Implementation
- `rec_tracker` agent: from monthly generation (warehouse) compute REC/SREC issuance, track sale/retirement
  and proceeds (proceeds flow to AR/CFADS). MACRS/ITC schedules generated from asset basis for tax + lender
  packs (F6); shared with the tax-equity flip model (F2).

### Dashboard — **REC/Tax** tab (new) or Capital & DSCR sub-tab
- `GET /api/finance/recs?llc=&year=` — issuance/sale/retirement + proceeds.
- `GET /api/finance/depreciation?llc=&year=` — MACRS/ITC schedule.
- RBAC: `finance`/`admin`.

### Config
`config/incentives.json` (REC program per state, ITC %, MACRS basis).

**Effort:** M · **Depends on:** warehouse generation, finance_db, F2 (shares ITC/MACRS). *(Wave 5.)*

---

## G3 — Insurance & Warranty Claims Management  *(superset — deferred, not in v2 core)*

**Origin:** original design set. **Gap:** benchmark Modules 2.5/3.6 (insurance claims, warranty packages). §19 #10.

### Data model (`office_manager_db`)
```sql
CREATE TABLE IF NOT EXISTS claims (
    claim_id      SERIAL PRIMARY KEY,
    claim_type    TEXT NOT NULL,            -- insurance | warranty | performance_guarantee
    project_co      TEXT, asset_kind TEXT, asset_ref INTEGER,
    counterparty  TEXT,                     -- insurer / OEM
    incident_id   INTEGER,                  -- om_db.incident_tracker (logical ref)
    contract_ref  INTEGER REFERENCES contracts(contract_id),
    amount_claimed DOUBLE PRECISION, amount_recovered DOUBLE PRECISION,
    status        TEXT DEFAULT 'open',      -- open | submitted | approved | denied | recovered
    package_ref   TEXT,                     -- Drive path of assembled package
    opened_at     TIMESTAMPTZ DEFAULT NOW(), closed_at TIMESTAMPTZ
);
```

### Implementation
- Auto-assemble a claim package (incident history + as-built/serials A5 + inspection evidence G4 + warranty
  terms C3); Gemini drafts the cover narrative. Track to recovery; recoveries feed cash/AR and DSCR CFADS.
  Storage warranty breaches (B4) auto-open a `performance_guarantee` claim.

### Dashboard — **Claims** tab or Contracts sub-tab
- `GET /api/claims` / `POST` / `PUT /<id>` — pipeline board; `POST /api/claims/<id>/package` — assemble.
- RBAC: `finance`/`field_ops`.

**Effort:** M · **Depends on:** C3, A5, G1, G4. *(Deferred.)*

---

## G4 — Drone / Aerial Thermal (Partner Integration)  *(superset — deferred, not in v2 core)*

**Origin:** original design set + v2 §11 build/partner matrix ("Pure Partner Integration"). Decision: **integrate, don't build** — protects the cost thesis.

### Implementation
- An import adapter ingests third-party inspection findings (Raptor Maps API / file export): anomalies,
  thermal severity, GPS, financial-loss estimates → store against the digital twin (A5) and auto-open claims (G3).
```sql
CREATE TABLE IF NOT EXISTS inspection_findings (
    id SERIAL PRIMARY KEY, site_id INTEGER REFERENCES site_registry(site_id),
    inspection_date DATE, source TEXT, anomaly_type TEXT, severity TEXT,
    equipment_ref INTEGER, est_loss_usd DOUBLE PRECISION, image_ref TEXT,
    raw JSONB, created_at TIMESTAMPTZ DEFAULT NOW()
);
```

### Dashboard — Inverter Matrix / Twin
- `GET /api/inspections?site=` — findings overlay; `POST /api/inspections/import` — upload/sync (admin).
- RBAC: `field_ops`/`admin`.

**Effort:** S (import adapter) · **Depends on:** A5, G3. *(Deferred.)*

---

## G5 — Investor / Stakeholder Portal  *(superset — deferred, not in v2 core)*

**Origin:** original design set. **Gap:** benchmark Modules 1.7/2.8 (self-serve stakeholder reporting).

### Implementation
- A **read-only** portal surface over the warehouse + finance data, scoped per entitled SPV: production vs
  P50/P90 (A2), P&L, DSCR/covenants (F4), reserves (F5), incident summary, and the F6 report-pack archive.
- New RBAC role `investor` + an `investor_entitlements(user_id, project_co)` table to scope visibility. Reuses
  IAP/Flask-Login + the existing dashboard shell with a restricted nav.

### Data model (`office_manager_db`)
```sql
CREATE TABLE IF NOT EXISTS investor_entitlements (
    user_id  INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
    project_co TEXT NOT NULL,
    PRIMARY KEY (user_id, project_co)
);
```

### Dashboard — **Investor Portal** (new top-level view for role `investor`)
- `GET /api/investor/overview` — entitled-SPV KPIs; `GET /api/investor/reports` — downloadable packs.
- RBAC: `investor` (data filtered to entitlements); `admin` manages entitlements.

**Effort:** M · **Depends on:** F4/F5/F6, A2, RBAC. *(Deferred.)*

---

## Cross-cutting summary — new RAG `doc_type`s introduced
`contract_clause` (G1) · `alert_precedent` (A3) · `tariff_rule` (B2/D1) · `claim_precedent` (G3, deferred) — all
via `core/vector_store.py` + `scripts/rag_index.py`, retrieval in try/except (degrade to static prompts).
