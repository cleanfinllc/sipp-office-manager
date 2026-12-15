# 05 — Pillar C: O&M Dispatch & Field Layer

Extends the strong v1.0 O&M Manager (economic dispatch + thread monitoring) toward benchmark field-ops depth.
All tables in **`om_db`**, extending `incident_tracker`/`vendor_contacts`/`dispatch_log`. Conventions: [00](00-conventions.md).

---

## C1 — SLA Clocks & Escalation

**Gap closed:** benchmark Modules 1.4/2.2 (SLA tracking with financial exposure); `new_features.md` C1. v1.0: thread monitoring, no SLA clock.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS sla_targets (
    sla_id         SERIAL PRIMARY KEY,
    vendor_id      INTEGER REFERENCES vendor_contacts(vendor_id),
    contract_ref   INTEGER,                 -- contracts(contract_id) (G1)
    priority       TEXT NOT NULL,           -- HIGH_PRIORITY | normal
    response_hours    DOUBLE PRECISION,
    arrival_hours     DOUBLE PRECISION,
    resolution_hours  DOUBLE PRECISION,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);
-- extend incident_tracker:
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS sla_response_due  TIMESTAMPTZ;
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS sla_resolution_due TIMESTAMPTZ;
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS sla_breached      BOOLEAN DEFAULT FALSE;
```

### Implementation
- On dispatch (`3-dispatch.py`), set SLA due timestamps from `sla_targets`. The 2 PM `om_threads` scan and a
  new lightweight `sla_sweep` (hourly Cloud Run Job, or folded into thread scan) flag breaches, surface the
  `revenue_at_risk_7day_usd` exposure, and auto-draft an escalation email.

### Dashboard — O&M Console additions
- `GET /api/om/sla` — open incidents with live countdown + breach badges.
- RBAC: `field_ops`/`analyst`.

### Config
`config/vendors.json` SLA terms (or DB-managed via G1 contracts).

**Effort:** M · **Depends on:** O&M Manager, G1 (contracts). *(Wave 3.)*

---

## C2 — Crew/Technician Management + Skill Matching

**Gap closed:** benchmark Modules 1.4/2.2 (assign by experience/specialization); `new_features.md` C2.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS technicians (
    technician_id  SERIAL PRIMARY KEY,
    vendor_id      INTEGER REFERENCES vendor_contacts(vendor_id),
    name           TEXT NOT NULL,
    email          TEXT,
    phone          TEXT,
    skills         JSONB DEFAULT '[]',      -- ['inverter','string','battery','medium_voltage']
    certifications JSONB DEFAULT '[]',      -- [{name, expires}]
    home_lat       DOUBLE PRECISION,
    home_lon       DOUBLE PRECISION,
    active         BOOLEAN DEFAULT TRUE,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);
```

### Implementation
- Dispatch suggests best-fit crew by required skill (derived from `fault_type`/`device_type`) and proximity
  (reuse `core/geo_clustering.py` haversine to site lat/lon). Cert-expiry reminders reuse the entity-calendar pattern.

### Dashboard — O&M Console / Admin
- `GET /api/om/technicians` / `POST` / `PUT` — roster; `GET /api/om/dispatch-suggest/<incident_id>` — ranked crews.
- RBAC: `field_ops`/`admin`.

**Effort:** M · **Depends on:** vendor model, geo-clustering. *(Wave 3.)*

---

## C3 — Spare-Parts Inventory & Warranty Tracking

**Gap closed:** benchmark Module 2.2 (spare parts, warranty per component); `new_features.md` C3. v1.0: none.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS parts_inventory (
    part_id       SERIAL PRIMARY KEY,
    sku           TEXT, name TEXT NOT NULL,
    category      TEXT,                     -- inverter | module | combiner | bess_module | bos
    qty_on_hand   INTEGER DEFAULT 0,
    reorder_point INTEGER DEFAULT 0,
    location      TEXT,
    unit_cost     DOUBLE PRECISION,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS equipment_warranty (
    id            SERIAL PRIMARY KEY,
    asset_kind    TEXT NOT NULL,            -- inverter | module | storage | meter
    asset_ref     INTEGER,                  -- inverter_id / storage_id / site_id
    serial_number TEXT,
    oem           TEXT,
    warranty_start DATE, warranty_end DATE,
    terms_ref     INTEGER,                  -- contracts(contract_id)
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_warranty_end ON equipment_warranty(warranty_end);
```

### Implementation
- Low-stock alerts (qty ≤ reorder_point) and warranty-expiry reminders → tasks/email. Warranty rows feed
  claims (G2) and storage augmentation (B4). Parts consumed on a work order decrement on-hand.

### Dashboard — O&M Console → "Inventory" sub-tab
- `GET /api/om/parts` / `POST` / `PUT` — inventory; `GET /api/om/warranty?expiring=90` — expiring warranties.
- RBAC: `field_ops`/`admin`.

**Effort:** M · **Depends on:** registries, G1. *(Wave 3.)*

---

## C4 — Preventive-Maintenance Scheduler

**Gap closed:** benchmark service scheduling/calendar; `new_features.md` C4.

### Data model (`om_db`)
```sql
CREATE TABLE IF NOT EXISTS pm_templates (
    pm_id         SERIAL PRIMARY KEY,
    name          TEXT NOT NULL,            -- panel wash, IR scan, inverter service, battery check
    applies_to    TEXT,                     -- site | inverter | storage
    cadence_months INTEGER NOT NULL,
    checklist     JSONB,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pm_work_orders (
    pm_wo_id      SERIAL PRIMARY KEY,
    pm_id         INTEGER REFERENCES pm_templates(pm_id),
    site_id       INTEGER REFERENCES site_registry(site_id),
    due_date      DATE NOT NULL,
    status        TEXT DEFAULT 'scheduled', -- scheduled | dispatched | complete
    completed_at  DATE,
    incident_id   INTEGER REFERENCES incident_tracker(incident_id),
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
```

### Agent / pipeline — `pm_scheduler`
- `modules/pm-scheduler/scripts/run-pm-scheduler.py`: generate due `pm_work_orders` from templates×assets,
  auto-create tasks/dispatch drafts, mark complete from field/thread signals. Schedule: daily 6:45 AM. `cloud_run: true`.

### Dashboard — O&M Console → "PM Calendar" sub-tab
- `GET /api/om/pm?from=&to=` — calendar; `POST /api/om/pm/complete` — close out.
- RBAC: `field_ops`.

**Effort:** S · **Depends on:** registries, dispatch. *(Wave 3.)*

---

## C5 — Field Mobile (Offline-Capable PWA)  *(superset — deferred, not in v2 core)*

**Origin:** original design set (not in `new_features_2.md`). **Gap closed:** benchmark RS Mobile / enSights app (offline field ops). v1.0: desktop web only.

### Implementation
- A responsive **PWA** view (service worker + IndexedDB cache) over existing O&M data: assigned work orders,
  GPS-to-equipment (site lat/lon), photo capture, checklist completion → sync to `incident_tracker`/`pm_work_orders`/`labor_entries`.
- New RBAC role `field_tech` (writes only own-assigned work orders). Reuses the Flask app + IAP; serves a
  separate lightweight template; no native build.

### Dashboard / API
- `GET /api/field/assignments` (scoped to actor), `POST /api/field/complete`, `POST /api/field/photo` (Drive/GCS upload), `POST /api/field/sync`.
- RBAC: `field_tech`.

**Effort:** L · **Depends on:** C1–C4 (to populate), storage provider for photos. *(Wave 5.)*
