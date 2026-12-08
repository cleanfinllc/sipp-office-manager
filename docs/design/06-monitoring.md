# 06 — Pillar A: Monitoring Breadth & Intelligence

Takes monitoring from AlsoEnergy-only + NL live mode to hardware-agnostic, KPI-rich, AI-prioritized.
**Authoritative scope: `new_features_2.md` §8** (A1–A3). A4–A5 are **superset (deferred — not in v2 core)**,
preserved from the original design set. Adds a **monitoring-provider abstraction** mirroring `core/providers/`.
KPI/correlation/twin tables in **`om_db`**. Conventions: [00](00-conventions.md).

---

## A1 — Multi-OEM Provider Abstraction Layer

**v2 ref:** §8 A1. **Gap:** AlsoEnergy-only. Benchmark connects SolarEdge, Enphase, Huawei, Sungrow, SMA, Fronius. §19 #7.

### Implementation — provider abstraction
```
core/providers/monitoring/
    base.py      ← MonitoringProvider ABC: get_sites(), get_production(site, range),
                   get_alerts(site), get_devices(site)  → normalized models
    alsoenergy.py← wraps existing PowerTrack MCP path
    solaredge.py ← SolarEdge Monitoring API
    enphase.py   ← Enphase Enlighten API
    factory.py   ← per-site provider from config/monitoring.json
```
- Normalized production/alert model lands in `om` tables (A2) regardless of OEM. Per-site credentials via the
  secrets provider. Start with **SolarEdge + Enphase** (most common in DG); others follow the same ABC.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS monitoring_sources (
    id            SERIAL PRIMARY KEY,
    site_id       INTEGER REFERENCES site_registry(site_id),
    provider      TEXT NOT NULL,            -- alsoenergy | solaredge | enphase | ...
    external_site_id TEXT,
    credential_ref TEXT,                    -- secret name
    active        BOOLEAN DEFAULT TRUE,
    UNIQUE(site_id, provider)
);
```

### Config
`config/monitoring.json` — per-site provider + external id + credential ref.

**Effort:** L (per-adapter M) · **Depends on:** secrets provider. *(Wave 4.)*

---

## A2 — Dollar-Quantified Performance Analytics (PR & Yield Gap)

**v2 ref:** §8 A2. **Gap:** benchmark Modules 1.2/1.3 (PR, availability, expected-vs-actual ranked by $). v1.0: capacity factor only.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS performance_baseline (
    id            SERIAL PRIMARY KEY,
    site_id       INTEGER REFERENCES site_registry(site_id),
    month         INTEGER NOT NULL,
    p50_kwh       DOUBLE PRECISION,
    p90_kwh       DOUBLE PRECISION,
    expected_pr   DOUBLE PRECISION,
    UNIQUE(site_id, month)
);

CREATE TABLE IF NOT EXISTS performance_kpi_daily (
    id            SERIAL PRIMARY KEY,
    site_id       INTEGER REFERENCES site_registry(site_id),
    report_date   DATE NOT NULL,
    actual_kwh    DOUBLE PRECISION,
    expected_kwh  DOUBLE PRECISION,         -- weather-adjusted
    performance_ratio DOUBLE PRECISION,
    availability_pct DOUBLE PRECISION,
    yield_gap_kwh DOUBLE PRECISION,
    yield_gap_usd DOUBLE PRECISION,         -- gap × effective PPA rate (reuse economic-dispatch $ logic)
    UNIQUE(site_id, report_date)
);
```

### Implementation
- Computed in `om_manager` (extend `1-parse-alsoEnergy.py` / new `6-kpi.py`) using weather-adjusted expected
  output (A4) and effective rate (D1). **Yield gap ranked by dollar impact** — the same revenue-at-risk lens
  already used for dispatch, pushing high-loss items to the top of the queue. P50/P90 seeded from the
  production model per site.
- **Warehouse:** extend `fact_incidents`/add `fact_performance` for portfolio PR/availability trends. Feeds F6 lender packs and D2 availability adjustments.

### Dashboard — Inverter Matrix / Overview
- `GET /api/performance/kpis?site=&range=` — PR/availability/yield-gap; `GET /api/performance/underperformers` — ranked by $.
- RBAC: `field_ops`/`analyst`.

**Effort:** M · **Depends on:** A4 (weather, deferred — falls back to clear-sky model meanwhile), D1 (rate). *(Wave 4.)*

---

## A3 — Cross-Inverter Correlation Filter (AI False-Positive Reduction)

**v2 ref:** §8 A3. **Gap:** raw pass-through alerting creates noise from minor cloud transients / localized
events. Benchmark's PLC-quality differentiator, at SIPP scale. v1.0: AE alerts pass straight to the O&M queue.

**Build:** before raising a single-inverter fault ticket, analyze adjacent inverter trends across the active
site. If an entire geographic sector shows a **uniform, localized output drop under otherwise standard
conditions**, classify it as a weather transient or grid-curtailment event and **suppress the single-inverter
ticket** (log it instead of dispatching). Cuts false positives without a separate AI pipeline — reuses
`core/geo_clustering.py` for spatial adjacency and a RAG `doc_type='alert_precedent'` over historical incidents.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS alert_correlation_log (
    id              SERIAL PRIMARY KEY,
    ae_site_name    TEXT NOT NULL,
    report_date     DATE NOT NULL,
    inverter_count_affected INTEGER,
    site_inverter_count     INTEGER,
    uniform_drop_pct DOUBLE PRECISION,      -- magnitude of the correlated drop
    classification  TEXT NOT NULL,          -- weather_transient | curtailment | genuine_fault
    confidence      DOUBLE PRECISION,
    suppressed      BOOLEAN DEFAULT FALSE,  -- true = ticket suppressed
    incident_id     INTEGER,                -- set when a genuine fault was still raised
    basis           TEXT,                   -- inputs for audit
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(ae_site_name, report_date, classification)
);
```

### Implementation
- Insert a correlation step in `om_manager` triage (`2-triage.py`): for each candidate fault, compare the
  inverter's drop against its site/cluster peers over the same interval. If ≥ N peers show a correlated
  uniform drop under normal weather, mark `weather_transient`/`curtailment` and **suppress** (write
  `alert_correlation_log`, do not dispatch). Isolated drops pass through as genuine faults. Gemini (with the
  `alert_precedent` RAG context) adjudicates borderline cases. **Always logged; degrade to pass-through on any failure.**

### Orchestrator
- **AE Live / O&M Console:** alerts show an `actionable` vs `suppressed` badge with the classification.

### Dashboard — O&M Console
- `GET /api/om/alert-quality` — suppression log (audit: what was suppressed and why).
- RBAC: `field_ops`.

**Effort:** M · **Depends on:** geo-clustering, RAG, A2 (weather context). *(Wave 4.)*

---

## A4 — Weather/Irradiance & Load Fusion  *(superset — deferred, not in v2 core)*

**Origin:** original design set. **Gap:** benchmark Module 1.1/1.3 (weather enrichment). v1.0: raw AE pass-through.

### Implementation
- Persist irradiance/weather (available via PowerTrack `get_site_weather` + a weather API) to compute
  weather-adjusted expected output (A2) and feed the EMS forecast (B2).
```sql
CREATE TABLE IF NOT EXISTS weather_daily (
    id SERIAL PRIMARY KEY, site_id INTEGER REFERENCES site_registry(site_id),
    report_date DATE, ghi_wh_m2 DOUBLE PRECISION, poa_wh_m2 DOUBLE PRECISION,
    temp_avg_c DOUBLE PRECISION, source TEXT, UNIQUE(site_id, report_date)
);
```

**Effort:** M · **Depends on:** monitoring data. *(Deferred; unblocks A2/A3 weather-adjustment and B2 forecast when built.)*

---

## A5 — Digital Twin / As-Built Registry  *(superset — deferred, not in v2 core)*

**Origin:** original design set. **Gap:** benchmark Module 1.1/3.1 digital twin (equipment-level system of record). §19 #9 (SIPP-scale).

### Implementation
- Enrich `site_registry`/`inverter_registry`/`storage_registry` into an equipment graph: serial numbers,
  CAD/spec docs (Drive refs), install/commissioning data, full anomaly history (already in `incident_tracker`).
  No 3D — a normalized, geo-referenced as-built record.
```sql
CREATE TABLE IF NOT EXISTS as_built_documents (
    id            SERIAL PRIMARY KEY,
    asset_kind    TEXT NOT NULL, asset_ref INTEGER,
    doc_type      TEXT,                     -- cad | datasheet | warranty | commissioning | photo
    drive_path    TEXT, uploaded_at TIMESTAMPTZ DEFAULT NOW()
);
```
- Adds `serial_number` columns to the registries (additive migration). Feeds G3 claims + G4 drone import (superset).

**Effort:** M · **Depends on:** registries, storage provider. *(Deferred.)*
