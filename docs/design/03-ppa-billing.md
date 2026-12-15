# 03 — Pillar D: PPA Billing & Revenue Engine

Upgrades the flat-rate `ppa_invoicing` agent to handle real PPA structures. Rate data lives in **`om_db`**
(next to `site_registry.ppa_rate_per_kwh`, the current source of truth); invoicing continues to write
`office_manager.invoice_drafts`. Conventions: [00](00-conventions.md).

---

## D1 — Rate Engine (escalators / tiered / TOU)

**Gap closed:** SIPP bills a single `ppa_rate_per_kwh`; benchmark handles escalating/tiered/volumetric/demand. `new_features.md` D1.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS ppa_rate_schedule (
    rate_id        SERIAL PRIMARY KEY,
    project_co       TEXT NOT NULL,
    effective_date DATE NOT NULL,
    structure      TEXT NOT NULL,            -- flat | escalator | tiered | tou | demand
    base_rate_per_kwh DOUBLE PRECISION,
    escalator_pct  DOUBLE PRECISION DEFAULT 0,   -- annual %
    escalator_anniversary TEXT,             -- MM-DD the escalator applies
    tou_periods    JSONB,                    -- [{name,start_h,end_h,dow[],rate_per_kwh}]
    tiers          JSONB,                    -- [{up_to_kwh, rate_per_kwh}]
    demand_charge_per_kw DOUBLE PRECISION,
    floor_rate     DOUBLE PRECISION,
    ceiling_rate   DOUBLE PRECISION,
    notes          TEXT,
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, effective_date)
);
```
Backward-compatible: a single `structure='flat'` row == today's behavior. Seed from existing
`site_registry.ppa_rate_per_kwh` for all LLCs (migration backfill).

### Migration
`migrations/om_db/versions/` — `add_ppa_rate_schedule` + data backfill from `site_registry`.

### Implementation
- `core/billing/rate_engine.py` — `resolve_rate(project_co, period, kwh_by_interval)` returns the
  period-correct effective rate / line items (applies escalator by anniversary count, tier boundaries,
  TOU bucketing, floor/ceiling). Used by `ppa_invoicing` step 2 (`2-process-uptime-report.py`).

### Orchestrator
- **Analyst:** "what's the effective PPA rate at <LLC> in 2027 after escalation?" via `ppa_rate_schedule`.
- Warehouse `fact_ppa_revenue.effective_rate` becomes structure-aware.

### Dashboard — AR Tools tab → "Rate Schedules" sub-tab (or Admin → Billing)
- `GET /api/billing/rates` / `POST` / `PUT /<rate_id>` — view/maintain schedules.
- RBAC: `finance`/`admin`.

### Config
`config/ppa-rates.json` (per-tenant seed) + `examples/` template.

**Effort:** M · **Depends on:** `ppa_invoicing` agent. *(Wave 2.)*

---

## D2 — Curtailment & Availability Adjustments

**Gap closed:** benchmark Domain 1 curtailment adjustment tracking; `new_features.md` D2.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS billing_adjustments (
    adj_id         SERIAL PRIMARY KEY,
    project_co       TEXT NOT NULL,
    period         TEXT NOT NULL,            -- YYYY-MM
    adj_type       TEXT NOT NULL,            -- curtailment | deemed_generation | availability | true_up
    kwh_delta      DOUBLE PRECISION,
    amount_usd     DOUBLE PRECISION,
    basis          TEXT,                     -- contract clause / source
    source_ref     TEXT,                     -- monitoring event / incident id
    created_at     TIMESTAMPTZ DEFAULT NOW()
);
```

### Implementation
- Pull curtailment/availability from monitoring (A2 availability, incident downtime) → compute deemed-generation
  or adjustment per the contract clause (G1). `ppa_invoicing` adds adjustment lines; basis stored for audit.

### Dashboard
- `GET /api/billing/adjustments?llc=&period=` — adjustment lines for review before send.
- RBAC: `finance`.

**Effort:** M · **Depends on:** D1, A2 (availability), G1 (contract terms). *(Wave 4.)*

---

## D3 — Meter-Grade Revenue True-Up

**Gap closed:** benchmark "links invoices to actual metered generation" + revenue validation; `new_features.md` D3.

### Implementation
- Reconcile invoiced kWh (from uptime report) against revenue-grade meter reads (monitoring / utility feed);
  produce monthly true-up lines (as `billing_adjustments.adj_type='true_up'`) and a variance report.
- Feeds AR recon accuracy and DSCR CFADS quality (F2).

### Dashboard — AR Tools
- `GET /api/billing/true-up?period=` — invoiced vs metered vs variance per LLC.
- RBAC: `finance`/`analyst`.

### Config
Meter source per site in `config/sites.json` / `config/monitoring.json`.

**Effort:** M · **Depends on:** D1, AR checker, A1 meter data. *(Wave 2–4.)*
