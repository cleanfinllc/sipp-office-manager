# 01 — Pillar B: Storage & BESS (net-new)

Makes "solar **& storage**" literally true. v1.0 models only PV. AlsoEnergy PowerTrack already exposes
battery hardware via the MCP `get_hardware*` tools, so the live telemetry path reuses the existing AE
integration. All storage data lives in **`om_db`** alongside sites/inverters. Conventions: [00](00-conventions.md).

---

## B1 — Storage Asset Registry & Monitoring

**Gap closed:** benchmark Module 1.8 (live battery analysis, SOH, cross-vendor BESS); `new_features.md` B1. v1.0: none.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS storage_registry (
    storage_id            SERIAL PRIMARY KEY,
    site_id               INTEGER REFERENCES site_registry(site_id),
    project_co              TEXT NOT NULL,
    ae_site_name          TEXT,
    ae_hardware_numeric_id TEXT,            -- maps to PowerTrack hardware
    oem                   TEXT,             -- Tesla, Sungrow, LG, Fluence, …
    model_string          TEXT,
    rated_power_kw        DOUBLE PRECISION,
    rated_energy_kwh      DOUBLE PRECISION,
    install_date          DATE,
    chemistry             TEXT DEFAULT 'LFP',
    warranty_soh_floor_pct  DOUBLE PRECISION,   -- e.g. 70
    warranty_throughput_mwh DOUBLE PRECISION,   -- lifetime energy guarantee
    augmentation_schedule JSONB DEFAULT '[]',
    created_at            TIMESTAMPTZ DEFAULT NOW(),
    updated_at           TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(ae_site_name, ae_hardware_numeric_id)
);

CREATE TABLE IF NOT EXISTS bess_daily_summary (
    summary_id      SERIAL PRIMARY KEY,
    storage_id      INTEGER NOT NULL REFERENCES storage_registry(storage_id),
    report_date     DATE NOT NULL,
    soc_avg_pct     DOUBLE PRECISION,
    soc_min_pct     DOUBLE PRECISION,
    soc_max_pct     DOUBLE PRECISION,
    soh_pct         DOUBLE PRECISION,
    cycles          DOUBLE PRECISION,         -- equivalent full cycles that day
    throughput_kwh  DOUBLE PRECISION,
    rte_pct         DOUBLE PRECISION,         -- round-trip efficiency
    availability_pct DOUBLE PRECISION,
    max_temp_c      DOUBLE PRECISION,
    revenue_usd     DOUBLE PRECISION,         -- realized value that day (from B2)
    source_file     TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(storage_id, report_date)
);
CREATE INDEX IF NOT EXISTS ix_bess_daily_storage_date ON bess_daily_summary(storage_id, report_date);
```

### Migration
`migrations/om_db/versions/` — revision `add_storage_registry_and_bess_summary`.

### Agent / pipeline — `storage_manager`
- `modules/storage-manager/scripts/`: `1-pull-telemetry.py` (AE/OEM → daily SOC/SOH/throughput/RTE/cycles),
  `2-summarize.py` (write `bess_daily_summary`, compute equivalent cycles), `3-alerts.py`
  (SOH-below-floor, low availability, thermal → `incident_tracker` reusing the OM fault path),
  `run-storage-manager.py`.
- Schedule: daily 7:15 AM (after `om_manager`). `cloud_run: true`. Triggers: `storage`, `battery`, `bess`, `soh`, `state of charge`.

### Orchestrator
- **AE Live:** add `query_storage_registry` local tool so "how's the Entity2 battery SOH this week" resolves live + historical.
- **Warehouse:** `fact_storage(storage_id, project_co, month, throughput_mwh, avg_soh_pct, avg_rte_pct, availability_pct, revenue_usd)`.
- **Analyst:** joinable immediately (om attached).

### Dashboard — **Storage** tab (new)
- `GET /api/storage/units` — registry + latest summary per unit (SOH/SOC/availability tiles).
- `GET /api/storage/unit/<int:storage_id>` — trend series (SOH, cycles, throughput, RTE).
- `GET /api/storage/alerts` — open storage incidents.
- RBAC: `field_ops` + `analyst` (read), `admin`.
- UI mirrors the Inverter Matrix grid: per-unit cards color-coded by SOH band (green ≥90, yellow 80–90, red <80) with geo-cluster toggle reuse.

### Config
`config/storage.json` (assets: per-unit OEM/model/ratings/warranty — `examples/` template); extend `config/sites.json` for storage-bearing sites.

**Effort:** L · **Depends on:** AE MCP path, §1 (om attached — already).

---

## B2 — EMS / Real-Time Dispatch Optimization & Market Sync

**v2 ref:** §3 B2. **Gap closed:** benchmark Module 1.8 (optimized dispatch, tariff logic, demand-charge
reduction, arbitrage, ancillary). Per v2, ingests **both** static TOU tariffs **and external dynamic
wholesale/nodal market price feeds** (real-time ISO/RTO LMP via open API) to weigh demand-charge mitigation
vs. merchant price arbitrage against realized cycles.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS tariff_schedule (
    tariff_id      SERIAL PRIMARY KEY,
    project_co       TEXT NOT NULL,
    utility        TEXT,
    effective_date DATE NOT NULL,
    season         TEXT,                     -- summer/winter/all
    tou_periods    JSONB NOT NULL,           -- [{name, start_h, end_h, dow[], $/kwh}]
    demand_charge_per_kw DOUBLE PRECISION DEFAULT 0,
    export_rate_per_kwh  DOUBLE PRECISION,
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, effective_date, season)
);

CREATE TABLE IF NOT EXISTS dispatch_recommendation (
    rec_id         SERIAL PRIMARY KEY,
    storage_id     INTEGER NOT NULL REFERENCES storage_registry(storage_id),
    interval_start TIMESTAMPTZ NOT NULL,
    action         TEXT NOT NULL,            -- charge | discharge | hold
    target_soc_pct DOUBLE PRECISION,
    est_value_usd  DOUBLE PRECISION,
    value_stack    JSONB,                    -- {arbitrage, demand_charge, self_consumption, ancillary}
    basis          TEXT,                     -- inputs/assumptions for audit
    realized_value_usd DOUBLE PRECISION,     -- backfilled next day
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(storage_id, interval_start)
);

CREATE TABLE IF NOT EXISTS market_price_feed (
    id             SERIAL PRIMARY KEY,
    iso            TEXT NOT NULL,            -- caiso | pjm | ercot | miso | isone | nyiso
    node           TEXT,                     -- pricing node / hub
    interval_start TIMESTAMPTZ NOT NULL,
    lmp_per_mwh    DOUBLE PRECISION,         -- locational marginal price
    price_type     TEXT DEFAULT 'rt',        -- rt (real-time) | da (day-ahead)
    source         TEXT,
    UNIQUE(iso, node, interval_start, price_type)
);
```

### Agent / pipeline
- Extend `storage_manager`: `4-optimize.py` runs a daily dispatch plan against `tariff_schedule` + the
  PV/load forecast (A4) and writes `dispatch_recommendation`; `5-reconcile.py` backfills `realized_value_usd`
  and the realized-vs-optimal gap. **Start advisory** (no setpoint writes); optional OEM setpoint write later where the API allows.

### Orchestrator
- **Analyst:** "what's the arbitrage value captured at <site> this month vs optimal?" via `dispatch_recommendation`.
- **Warehouse:** value-stack columns roll into `fact_storage.revenue_usd`.

### Dashboard — Storage tab additions
- `GET /api/storage/dispatch/<int:storage_id>` — today's plan + realized-vs-optimal sparkline.
- `GET /api/storage/value-stack` — portfolio value-stack breakdown (stacked bar).
- RBAC: `field_ops`/`analyst` read; tariff edits `admin`/`finance`.

### Config
`config/tariffs.json` (or DB-managed via an admin editor). Optimizer params (DoD limits, reserve SOC) in `config/storage.json`.

**Effort:** XL · **Depends on:** B1, A4 (forecast), tariff config. *(Wave 3.)*

---

## B3 — BESS Economics & Sizing Calculator

**Gap closed:** benchmark BESS Calculator (optimal size for incentives; DoD/RTE/cycle trade; value stacking); `new_features.md` B3.

### Data model
No persistent table required for the calculator itself; persist saved scenarios in
`office_manager_db.bess_scenarios(id, project_co, name, inputs JSONB, outputs JSONB, created_by, created_at)`
for reuse/sharing.

### Implementation
- `core/bess_calculator.py` — pure model: given load+PV profile, tariff (B2), incentive program, and
  DoD/RTE/cycle-life params, returns recommended power/energy sizing and a lifetime-return vs.
  longevity trade curve. No agent (interactive).
- **Analyst-mode hook:** "size a battery for <site> under <program>" routes to the calculator and returns a narrative + table.

### Dashboard — Storage tab → "Sizing" sub-tab
- `POST /api/storage/size` — body {project_co, profile_ref, tariff_ref, program} → sizing + curve.
- `GET/POST /api/storage/scenarios` — list/save scenarios.
- RBAC: `finance`/`admin`.

**Effort:** M · **Depends on:** B1/B2 data, tariff config.

---

## B4 — Storage Warranty & Augmentation Tracking

**Gap closed:** throughput/SOH warranty guarantees + augmentation planning (storage-specific finance); `new_features.md` B4.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS storage_warranty_status (
    id                 SERIAL PRIMARY KEY,
    storage_id         INTEGER NOT NULL REFERENCES storage_registry(storage_id),
    as_of_date         DATE NOT NULL,
    cumulative_throughput_mwh DOUBLE PRECISION,
    measured_soh_pct   DOUBLE PRECISION,
    throughput_used_pct DOUBLE PRECISION,    -- vs warranty_throughput_mwh
    soh_margin_pct     DOUBLE PRECISION,     -- measured - warranty floor
    augmentation_due   BOOLEAN DEFAULT FALSE,
    projected_breach_date DATE,
    created_at         TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(storage_id, as_of_date)
);
```

### Pipeline
- Extend `storage_manager` `3-alerts.py`: roll up `bess_daily_summary` throughput, compare to warranty caps
  and SOH floor, project breach date by trend; raise an incident + (Wave 5) auto-open a claim (G2) and a
  reserve drawdown flag (F3) when augmentation is due.

### Dashboard
- `GET /api/storage/warranty` — per-unit throughput-used %, SOH margin, projected-breach, augmentation-due flags.
- RBAC: `finance`/`field_ops`.

### Config
Warranty terms live in `storage_registry` (B1) + `config/contracts` (G1 cross-link).

**Effort:** S · **Depends on:** B1, G1 (contracts), F3 (reserves). *(Wave 3.)*
