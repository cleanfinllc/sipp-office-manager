# Energy Data Layer — Monitoring Providers, Feeds, and KPIs

> Audience: AI coding agents. Every non-obvious claim carries a `file:line` or test
> anchor. No tenant identity appears here — real entity/site names live in
> `config/local/` (gitignored); placeholders like `<entity>` / `<site>` are used
> throughout.

## What this layer is

The pipeline that turns multi-OEM solar/BESS telemetry (AlsoEnergy, SolarEdge,
Enphase, Tesla, SMA) into the `om_db` tables the O&M, invoicing and finance agents
read. Three separable pieces:

1. **Equipment map** — which platform serves which *physical* site, at what priority
   (`physical_sites` + `monitoring_sources` + `monitoring_devices`, resolved by
   `core/providers/monitoring/resolver.py`).
2. **Provider layer** — one abstract `MonitoringProvider` with a declared-capability
   model (`core/providers/monitoring/base.py:15`, `capabilities.py:15`).
3. **Derived tables** — daily CF/energy history, uptime, KPIs, BESS summaries, and a
   report-only cross-feed discrepancy table.

```mermaid
flowchart TD
    subgraph Platforms
        AE[AlsoEnergy<br/>alsoenergy.py]
        SE[SolarEdge<br/>solaredge.py]
        EN[Enphase<br/>enphase.py]
        TS[Tesla<br/>tesla.py]
        SMA[SMA sandbox stub<br/>sma.py]
    end
    Platforms --> BASE[MonitoringProvider + Capability model<br/>base.py / capabilities.py / factory.py]
    MAP[(physical_sites +<br/>monitoring_sources +<br/>monitoring_devices)] --> RES[resolver.py<br/>SiteBinding: priority, role, credential_ref]
    CFG[config: sites.json / entities.json /<br/>energy-sources.json] -->|scripts/sync_energy_sources.py| MAP
    RES --> BASE
    BASE -->|primary feed| ING["om-manager 1-parse-alsoEnergy.py<br/>(API primary, Gmail brief fallback)"]
    ING --> CFD[(inverter_cf_daily +<br/>cf_daily_summary)]
    BASE -->|"crosscheck feed (role='crosscheck')"| XCK[scripts/crosscheck_feeds.py]
    XCK -->|report only| FDD[(feed_discrepancy_daily)]
    CFD --> KPI[scripts/populate_performance_kpi.py<br/>THE single writer]
    UPT[(site_uptime_daily<br/>from ppa-invoicing uptime report)] --> KPI
    KPI --> PKD[(performance_kpi_daily)]
    BASE -->|get_bess_data| BESS[storage-monitor] --> BDS[(bess_daily_summary)]
```

## Physical sites vs monitoring sources

`site_registry` is **one row per legal entity** (`project_co UNIQUE`,
`db/schema_postgres.sql:36`), so an entity with several physical arrays is still one
row there. Monitoring needs a finer grain:

| Table | Grain | Purpose | Anchor |
|---|---|---|---|
| `site_registry` | legal entity | PPA rate, kW, region; `entity_type` mirrors `entities.json` `type` — "project company LLCs" means `WHERE entity_type = 'spv'`, never a row count (CLAUDE.md § "Not Every Entity Is a Project Company") | `schema_postgres.sql:36-58` |
| `physical_sites` | physical array | name, capacity, lat/lon, IANA timezone; FK to the entity | `schema_postgres.sql:1108` |
| `monitoring_sources` | (physical site, provider) binding | `priority` (1 = primary feed), `role` (`primary` \| `crosscheck`), `external_site_id`, `credential_ref`, `active`. Multiple ACTIVE bindings per site are the design | `schema_postgres.sql:1125-1159`; unique on `(physical_site_id, provider)` |
| `monitoring_devices` | device per provider | the SAME physical inverter under each platform's addressing; rows for one device share `inverter_id` — that shared key enables per-device cross-checks. Non-AE lookups go `external_device_id -> this table -> inverter_id`, never through AE names | `schema_postgres.sql:1161-1178` |
| `inverter_registry` | AE-named device | AE-shaped naming survives unchanged (`ae_site_name`/`ae_inverter_name`); carries only the LATEST reading (`last_cf_*`) | `schema_postgres.sql:71-88` |

- Populated **from config** by `scripts/sync_energy_sources.py` (sites.json =
  physical grain seed; entities.json `monitoring_provider` = default binding;
  energy-sources.json = credential refs, timezones, extra bindings). Upserts only —
  a binding removed from config is a human retirement decision, never a sync delete
  (`sync_energy_sources.py:1-22`; `tests/unit/test_energy_sources_sync.py`).
- Unresolved AE external ids are stored NULL with a warning, never guessed from a
  name (`sync_energy_sources.py:17-19`).
- `core/providers/monitoring/resolver.py` answers "who serves this site?" as ordered
  `SiteBinding`s (`resolver.py:20-32`, `primary_binding` at `resolver.py:102`). It is
  data-only — it never instantiates a driver (`resolver.py:8-11`).

### Binding-scoped credentials

`resolver.provider_for(binding)` (`resolver.py:172-199`) builds the driver with the
**binding's own** credentials:

- **SolarEdge issues ONE API key PER SITE** — lookup order:
  `config/local/energy-sources.json -> solaredge_api_keys[external_site_id]`, then the
  binding's `credential_ref` via the secrets provider, then
  `SOLAREDGE_API_KEY_<siteId>`, then the legacy account-wide key
  (`resolver.py:110-169`). An unresolvable credential raises `CredentialUnresolved`
  — a named failure, never a silent empty-credential adapter (`resolver.py:120-131`).
- AlsoEnergy ignores per-binding credentials: the **token broker** is the only code
  allowed to trigger AE auth, because AE revokes all prior tokens on a new password
  login (`core/providers/monitoring/token_broker.py:1-28`; grep-guard in
  `tests/unit/test_token_broker.py`).
- Enphase/Tesla rotate their refresh token **on every use** — persistence is a
  correctness requirement. `local_overlay.py` reads writable store → seed file → env
  var and always writes rotations to the writable store
  (`credentials/monitoring-tokens.json`), because `config/` is mounted read-only in
  Docker (`core/providers/monitoring/local_overlay.py:1-38`;
  `tests/unit/test_monitoring_token_store.py`).
- Rate-limited platforms are **budgeted**: a file-backed daily counter raises
  `BudgetExhausted`, which callers degrade on (skip the crosscheck, never the
  primary serve). Budgets come from `energy-sources.json -> providers.<name>`;
  missing config means uncapped (`core/providers/monitoring/budget.py:1-19`;
  `tests/unit/test_energy_budget.py`).

## Provider interface and capabilities

`MonitoringProvider` (`base.py:15`) returns plain JSON-serialisable dicts. Every
driver declares `capabilities: frozenset[Capability]`; anything undeclared raises
`CapabilityError` — a named refusal, **never a stub shaped like data**
(`capabilities.py:1-9`). `CapabilityError` subclasses `NotImplementedError` so
existing handlers keep working (`capabilities.py:30-36`).

| Method | Capability gate | Returns / contract | Anchor |
|---|---|---|---|
| `list_sites` / `discover_devices` | `SITE_DISCOVERY` | site & normalized-hardware inventories | `base.py:47,195` |
| `get_energy_production(site, start, end, granularity)` | `ENERGY_DAILY`/`ENERGY_HOURLY` | `timestamp, energy_kwh, peak_power_kw, irradiance_wh_m2` | `base.py:72` |
| `get_inverter_data` | `INVERTER_TELEMETRY` | electricals per inverter | `base.py:94` |
| `get_daily_cf(site, day)` | `INVERTER_DAILY_CF` | `{device: {kwh, cf}}` — **None means UNKNOWN, contractually**; a 0% CF raises a ticket, so coercing unknown→0 is a defect | `base.py:153-164` |
| `get_hourly_cf(site, day)` | `ENERGY_HOURLY` | 24 slots, `None` for unreadable hours; values > 150% (data-gap catch-up bins) clamp to `None` | `base.py:166-174` |
| `get_expected_energy` | `EXPECTED_ENERGY` | actual vs modeled vs insolation | `base.py:176` |
| `get_meter_energy(site, year, month)` | `REVENUE_METER` | revenue-meter kWh (AE BinMonth Diff, live-verified against a billed invoice) | `base.py:186`; `alsoenergy.py:49-53` |
| `get_active_alerts` | `ALERTS` | active alarms | `base.py:137` |
| `get_bess_data(site, start, end)` | `BESS` | SOC/power/charge/discharge/temp rows — the ONLY storage-telemetry entry point (CLAUDE.md hard rule: an older lookup for a non-existent `get_storage_daily` silently wrote all-zero rows while reporting success) | `base.py:113-133` |

### Declared capabilities per driver (as shipped)

| Driver | Declares | Notes | Anchor |
|---|---|---|---|
| `alsoenergy` | SITE_DISCOVERY, ENERGY_DAILY, ENERGY_HOURLY, INVERTER_DAILY_CF, ALERTS, REVENUE_METER, EXPECTED_ENERGY | auth via token broker only | `alsoenergy.py:42-59` |
| `solaredge` | SITE_DISCOVERY, ENERGY_DAILY, ENERGY_HOURLY, ALERTS | INVERTER_TELEMETRY deliberately NOT declared — the old stub returned rows with every electrical field None | `solaredge.py:33-43` |
| `enphase` | SITE_DISCOVERY, ENERGY_DAILY, ALERTS | v4 basic plans return `[]` for alerts (pinned live) | `enphase.py:67-71` |
| `tesla` | BESS, SITE_DISCOVERY, ENERGY_DAILY | Fleet API has no inverter telemetry / alerts for energy sites | `tesla.py:60-67` |
| `sma` | **empty** | sandbox stub; the live-suite ratchet names the declarations to add once real data flows | `sma.py:70-74` |

Factory: `get_monitoring_provider(name, **cfg)` is a pure registry lookup — no config
file, name required, unknown name raises (`factory.py:26-60`). With no kwargs it
falls back to the adapter's `from_env()`. **Every adapter module must be imported in
`core/providers/monitoring/__init__.py`** — solaredge was fully written and
unreachable for months because that list omitted it (`__init__.py:4-10`; derived-list
guards in `tests/unit/test_energy_capabilities.py`).

## Data flow: provider → CF tables → KPIs

### Ingest (AE primary feed)

`modules/om-manager/scripts/1-parse-alsoEnergy.py` writes per-inverter daily rows to
`inverter_cf_daily` (`schema_postgres.sql:110-127`) and site rollups to
`cf_daily_summary` (`schema_postgres.sql:288`). Feed precedence is **API primary,
Gmail daily-brief fallback only when the API call fails** — pinned by
`tests/unit/test_cf_feed_precedence.py` (the old code ran the brief unconditionally
and its values stood unchallenged on reruns).

Provenance and semantics live in the row (`schema_postgres.sql:90-109` comments):

| Column | Contract |
|---|---|
| `cf_pct` | NULL = UNKNOWN. A parse/API failure is stored NULL-with-source, **never** a plausible zero — 0% classifies an inverter as non-working and raises a ticket |
| `source` | `api` (BinData) \| `brief` (Gmail fallback) \| `backfill_bindata` / `backfill_incident` (reconstructed history, never confused with measured capture) |
| `rated_kw` | the divisor cf_pct was ACTUALLY computed against (feed-extracted rating, registry-nameplate fallback) — snapshotted so a row is self-reconstructible (`tests/unit/test_cf_api_energy.py`) |
| `energy_kwh`, `hours_reported` | recovered from the hourly feed by inverting the CF transform exactly: `sum(cf·rated/100)` (`tests/unit/test_cf_api_energy.py`) |
| `site_avg_cf_pct` | excludes unknowns and non-working, so a dead inverter never drags the comparison bar down |

### CF / energy semantics — readable hours vs day total

From `docs/internal/DECISIONS.md:612-617` ("Daily CF pipeline", 2026-08-08):

- **api-sourced `energy_kwh` is the energy in READABLE hours, not always the metered
  day total.** The AE client's **>150% clamp** drops data-gap catch-up bins, so on a
  comm-gap day the api row can hold a fraction of the platform's day total while a
  gap-free day matches it exactly. Day-total energy lives in the
  `backfill_bindata`-sourced rows. The two sources answer **different questions**,
  and both say which via `source` + `hours_reported`.
- CF is **mean over readable hours**, and the clamp predates this pipeline. Changing
  either moves every classification threshold and is a separate owner decision — do
  not "fix" the discrepancy in passing (`base.py:166-174` restates the clamp for the
  provider layer).

### KPIs — one writer

`scripts/populate_performance_kpi.py` is `performance_kpi_daily`'s **single writer**
(CLAUDE.md § "Performance KPIs — One Writer"), enforced structurally by a repo sweep
in `tests/unit/test_kpi_one_writer.py` (a second writer,
`core/monitoring/kpi_populator.py`, once selected non-existent columns, swallowed the
exception, returned `[]`, and six tests passed against it — deleted 2026-08-02).

| KPI column | Computed as | Anchor |
|---|---|---|
| `actual_kwh` | Σ over the entity's arrays of `rated_kw × sun_hours × avg_cf/100` from `cf_daily_summary`, joined on a **normalised** site name (`_ae_norm`: dash variants unified, whitespace collapsed, lowercased — an en-dash silently halved a site's PR once) | `populate_performance_kpi.py:35-77` |
| `expected_kwh` | `weather_adjusted_baseline` monthly ÷ days, else `performance_baseline.p50_kwh` ÷ days | `populate_performance_kpi.py:79-114` |
| `performance_ratio` | `actual / expected` — a **production** measure | `populate_performance_kpi.py:116-119` |
| `availability_pct` | AVG of measured `site_uptime_daily.uptime_pct` for the entity's monitoring sites; **NULL when no uptime report covers the day — never guessed, never derived from actual/expected** (deriving it that way reported 100% during real outages; a "producing at all" check is liveness, not availability) | `populate_performance_kpi.py:121-144`; `schema_postgres.sql:1211-1215` |
| `yield_gap_kwh/usd` | `actual − expected`, priced by `ppa_rate_schedule.base_rate_per_kwh` | `populate_performance_kpi.py:146-162` |
| non-AE actuals | entities whose PRIMARY feed is another provider get `actual_kwh` via the equipment map + provider layer, in **this same script** (`_provider_actuals`) — no measured energy means nothing written, "unknown is not zero" | `populate_performance_kpi.py:287-389` |

Downstream test anchor: `tests/test_kpi_populator.py` seeds a synthetic site and
asserts real numbers against the production path.

### Cross-feed discrepancy detection

`scripts/crosscheck_feeds.py` compares the primary feed's site-level daily energy
against each `role='crosscheck'` binding and lands disagreements in
`feed_discrepancy_daily` (`schema_postgres.sql:1180-1203`):

| Rule | Detail |
|---|---|
| Report, never auto-repair | the primary feed's value lands in `inverter_cf_daily` REGARDLESS (schema comment + `crosscheck_feeds.py:5-8`) |
| `discrepancy_class` | `coverage_gap` (one side None, other a number — the datalogger-outage case the second feed exists for) vs `value_delta` (both measured, > tolerance apart) |
| Site-level on purpose | no second feed serves per-inverter daily energy (verified live 2026-08-13) — `crosscheck_feeds.py:10-14` |
| Table holds TODAY'S disagreements, not a log | a row now within tolerance is deleted (`crosscheck_feeds.py:20-22`) |
| Budget-aware | a `BudgetExhausted` secondary skips that site's crosscheck, never degrades the primary (`crosscheck_feeds.py:16-18`) |

Logic pinned by `tests/unit/test_crosscheck_feeds.py`.

## Uptime thresholds — 98% and 10% are different questions

`modules/ppa-invoicing/scripts/2-process-uptime-report.py` parses the platform uptime
report into `site_uptime_daily` and applies two thresholds that look redundant and are
not (CLAUDE.md § "PPA Uptime Thresholds"):

| Threshold | Scope | Flag | Meaning |
|---|---|---|---|
| `DEFAULT_UPTIME_THRESHOLD = 98.0` (`2-process-uptime-report.py:53`) | monthly average per site | `BELOW THRESHOLD` | O&M performance signal |
| `BILLING_ISSUE_THRESHOLD = 10.0` (`2-process-uptime-report.py:56`) | **any single day** | `BILLING ISSUE` | site was effectively down that day — a human must check PPA billing before invoicing |

The 10% flag is a **notification, never an automatic adjustment**: nothing downstream
writes `billing_adjustments` or alters an invoice (same rule as the curtailment
tracker). Do not reconcile the two numbers, raise 10% toward 98%, or wire the flag
into invoice generation.

## Name identity — exact match, never fuzzy

`core/inverter_names.py:23` is the ONE normaliser: strips trailing kW suffix,
parenthetical serial, and the `capacity` measurement-point keyword; **keeps the unit
number**, because `- Inv 1` vs `- Inv 2` is the entire identity of the device. Fuzzy
matching is the documented defect: difflib scores two sibling inverters ~0.97 because
everything agrees except the digit that IS the device (CLAUDE.md § "Ticket
Identity"). `scripts/report_ticket_identity.py` proposes fixes on exact normalised
names only and **writes nothing** — `tests/unit/test_ticket_identity_report.py:114`
fails the build on any INSERT/UPDATE/DELETE. Correlation-level joins use the SQL
normaliser `_ae_norm` for dash/whitespace drift only
(`populate_performance_kpi.py:35-46`).

## BESS monitoring

| Piece | Role | Anchor |
|---|---|---|
| `storage_registry` | one row per asset (nameplate kW/kWh, chemistry, warranty SOH floor); unique on `(project_co, model)` — a second registration once split telemetry and warranty metadata across two rows | `schema_postgres.sql:998-1023` |
| `bess_daily_summary` | daily charge/discharge, RTE, SOH, SOC min/avg/max, cycles, availability; unique `(storage_id, report_date)` | `schema_postgres.sql:1025-1046` |
| `run_storage_monitor` | fetches via `provider.get_bess_data` **only after** checking `Capability.BESS in provider.capabilities` — the old getattr probe for a non-existent method always missed and every asset silently recorded zeros while the run reported success | `modules/storage-monitor/scripts/run_storage_monitor.py:152-165` |
| Tesla driver | the BESS-capable driver (Powerwall SOC/flows) | `tesla.py:60,284` |
| Site-drop attribution | `core/monitoring/correlation.py:16` `classify_site_drop` classifies uniform multi-inverter drops (weather transient / curtailment / genuine fault) and is the required precursor to any curtailment attribution — the curtailment tracker itself never bills (CLAUDE.md hard rule) | `correlation.py:16-71` |

## Invariants

| Invariant | Enforced by |
|---|---|
| `performance_kpi_daily` has exactly one writer (`populate_performance_kpi.py`) | `tests/unit/test_kpi_one_writer.py` (repo sweep) |
| `availability_pct` is measured uptime, never derived from actual/expected | schema comment `schema_postgres.sql:1211-1215`; `populate_performance_kpi.py:121-131` |
| Unknown is never zero (CF, energy, BESS balance alike) | `base.py:153-164`; `populate_performance_kpi.py:350-356`; `tests/unit/test_ingest_inverter_cf.py` |
| API feed primary, Gmail brief only on API failure | `tests/unit/test_cf_feed_precedence.py` |
| api rows self-reconstructible: `cf × rated × hours / 100 = energy` | `tests/unit/test_cf_api_energy.py`; DECISIONS.md:617 |
| Crosscheck reports, never repairs the primary feed | `feed_discrepancy_daily` schema comment; `tests/unit/test_crosscheck_feeds.py` |
| Undeclared capability raises a NAMED error, never returns data-shaped nulls | `capabilities.py:30`; `tests/unit/test_energy_capabilities.py` (adapter list DERIVED from the registry) |
| Only the token broker may trigger AE auth | `tests/unit/test_token_broker.py` (grep guard) |
| Rotated OAuth tokens persist to the writable store, not env/config | `tests/unit/test_monitoring_token_store.py` |
| Ticket identity report writes nothing; name matching is exact | `tests/unit/test_ticket_identity_report.py:114-135` |
| Equipment-map sync upserts, never deletes | `tests/unit/test_energy_sources_sync.py` |
| 98% monthly vs 10% single-day thresholds stay separate; 10% never touches invoicing | `2-process-uptime-report.py:53-56`; CLAUDE.md § PPA Uptime Thresholds |
| "Project company LLCs" = `entity_type='spv'`, not a row count | `schema_postgres.sql:39-45`; `core/data_analyst.py` SCHEMA_CONTEXT |

## Where to change what

| Task | Touch |
|---|---|
| Add a monitoring provider | new driver in `core/providers/monitoring/` subclassing `MonitoringProvider` (`base.py:15`) with an honest `capabilities` frozenset (declare only what is live-verified — SMA's empty set + live-suite ratchet is the template, `sma.py:70`); `register_provider` in the module and **import it in `__init__.py:4-10`**; per-site credentials go through `resolver.provider_for` (`resolver.py:172`); `tests/unit/test_energy_capabilities.py` picks it up automatically from the registry |
| Bind a provider to a site | config, not code: `config/local/sites.json` / `entities.json` / `energy-sources.json`, then `python scripts/sync_energy_sources.py --dry-run` before the live upsert |
| Add a KPI metric | extend `_compute_site_kpi` in `scripts/populate_performance_kpi.py` + the `performance_kpi_daily` DDL in `db/schema_postgres.sql` (then `scripts/split_schema.py`) — never a second writer script (`tests/unit/test_kpi_one_writer.py` will fail one) |
| Add a site / entity | `entities.json` + `sites.json` in `config/local/`, sync scripts (`sync_portfolios`, `sync_energy_sources`); `site_registry.entity_type` must be honest — not every entity is an `'spv'` |
| Add BESS telemetry fields | provider `get_bess_data` return shape (`base.py:113`), `bess_daily_summary` DDL, and `run_storage_monitor`'s mapper — keep the capability check, never a getattr probe |
| Change CF or clamp semantics | don't, casually: mean-over-readable-hours and the >150% clamp move every classification threshold — owner decision (DECISIONS.md:617) |
| Add a crosscheck rule | `scripts/crosscheck_feeds.py` `classify()` (pure, pinned by `tests/unit/test_crosscheck_feeds.py`); output stays report-only |
