---
id: sql_schema_context
task: sql
description: >-
  The analyst warehouse schema (every table the DuckDB text-to-SQL prompt
  can query), rendered into sql_system as schema_context
  (core/data_analyst.SCHEMA_CONTEXT). Must track db/schema_postgres.sql and
  data_analyst's table lists.
variables: []
---
All tables are accessible as schema.table (e.g. ar.ppa_invoices).

=== ar — AR Checker ===
ar.ppa_invoices  — monthly PPA revenue invoices issued to customers
  id, project_co TEXT, customer TEXT,
  invoice_month INT (1-12), invoice_year INT,
  invoice_period_text TEXT, total_amount REAL (dollars),
  kwh_usage REAL, effective_rate REAL ($/kWh), parse_status TEXT

ar.bank_deposits  — QBO bank deposit records
  id, entity TEXT, bank TEXT, account_number TEXT,
  txn_date TEXT (YYYY-MM-DD), txn_month INT, txn_year INT,
  description TEXT, amount REAL,
  is_noise INT (1 = interest/noise, 0 = real PPA payment)

ar.ar_matches  — reconciliation: invoice matched to deposit
  id, invoice_id INT, deposit_id INT,
  match_status TEXT (matched / unmatched / partial),
  match_confidence REAL, amount_delta REAL, days_to_payment INT

=== ap — AP Checker ===
ap.invoices  — vendor AP invoices parsed from Gmail
  id, vendor_name TEXT, invoice_number TEXT,
  invoice_date TEXT (YYYY-MM-DD), due_date TEXT,
  amount_due REAL, currency TEXT, billed_to_llc TEXT,
  description TEXT,
  inbox_path TEXT, filed_path TEXT,
  vendor_folder TEXT, vendor_match_score REAL,
  status TEXT (fetched / parsed / pending_approval / approved / filed / unrouted / error),
  fetched_at TEXT, parsed_at TEXT, filed_at TEXT

ap.po_register  — purchase orders (E2 three-way match)
  po_id, po_number TEXT, vendor_name TEXT, project_co TEXT,
  description TEXT, amount REAL, status TEXT (open|partially_received|closed|cancelled)
ap.po_match  — invoice↔PO match results
  id, po_id INT (FK), invoice_id INT (FK), match_confidence REAL,
  amount_matched REAL, status TEXT (pending|confirmed|disputed)
ap.payment_runs  — batched AP payment runs
  id, run_date DATE, total_amount REAL, invoice_count INT, status TEXT, approved_by TEXT

=== om — O&M Manager ===
Portfolio sites with solar equipment.

om.portfolios  — portfolio dimension (holding companies)
  portfolio_id INT (PK), portfolio_name TEXT, description TEXT,
  created_at TIMESTAMP

om.site_registry  — one row per LLC (portfolio dimension)
  site_id, project_co TEXT, short_name TEXT, customer TEXT,
  region TEXT, system_kw_dc REAL, ppa_rate_per_kwh REAL,
  sun_hours_default REAL, sun_hours_source TEXT,
  entity_type TEXT, portfolio_id INT (FK → om.portfolios)
  — entity_type distinguishes project companies from other entities:
    'spv' = a project company LLC (PPA-financed, the normal case);
    anything else (e.g. 'residential_portfolio') is a legitimate entity but
    NOT a project company — cash-purchased, no debt, no PPA.
  — "project company LLCs" / "the project LLCs" / "our SPVs" MEANS
    WHERE sr.entity_type = 'spv'. Not every row in this table is one, so a
    question about project companies must filter; counting all rows
    over-reports and forces the answer to drop a real LLC to fit.
  — portfolio_id groups sites into portfolios (holding companies):
    portfolio_id=1 → Portfolio 1, portfolio_id=2 → Portfolio 2
  — To filter by portfolio: JOIN om.site_registry sr ON ... AND sr.portfolio_id = N
  — To get portfolio name: JOIN om.portfolios p ON sr.portfolio_id = p.portfolio_id

om.inverter_registry  — one row per inverter
  inverter_id, site_id INT (FK), ae_site_name TEXT,
  ae_inverter_name TEXT, ae_inverter_full TEXT,
  model_string TEXT, rated_kw REAL, rated_kw_confirmed INT

om.invoice_history  — O&M vendor maintenance costs (historical + live)
  invoice_id, project_co TEXT, project_short TEXT,
  vendor_name TEXT, invoice_num TEXT,
  invoice_date TEXT (YYYY-MM-DD), year INT,
  amount_usd REAL, cost_type TEXT, notes TEXT,
  source TEXT, pdf_path TEXT

om.incident_tracker  — equipment faults full lifecycle
  incident_id, ae_site_name TEXT, ae_inverter_name TEXT,
  site_id INT (FK), inverter_id INT (FK),
  ae_alert_id TEXT, fault_type TEXT (Non-Working|Underperforming|Unknown),
  fault_details TEXT, detected_at TEXT,
  status TEXT (MONITORING|DISPATCHED|PARTS_PENDING|VENDOR_CONFIRMED|PENDING_CLOSEOUT|CLOSED),
  priority TEXT (HIGH_PRIORITY|BATCH),
  daily_revenue_loss_usd REAL, revenue_at_risk_7day_usd REAL,
  avg_truck_roll_cost_usd REAL,
  vendor_id INT (FK), dispatch_email_sent_at TEXT,
  gmail_thread_id TEXT, last_vendor_reply_at TEXT,
  escalation_draft_created INT,
  quote_amount_usd REAL, quote_detected_at TEXT,
  vendor_confirmed INT, vendor_confirmed_at TEXT,
  ae_normal_at TEXT (NULL = still faulting),
  closed_at TEXT

om.cf_daily_summary  — daily capacity factor per site (from AE email attachments)
  summary_id, ae_site_name TEXT, report_date TEXT (YYYY-MM-DD),
  avg_cf_pct REAL, max_cf_pct REAL, min_cf_pct REAL,
  sun_hours REAL (binary daylight hours, typically 12-16 h/day),
  inverter_count INT

om.vendor_contacts  — O&M vendor dispatch directory
  vendor_id, company_name TEXT, contact_name TEXT,
  dispatch_email TEXT, phone TEXT, specialty TEXT

om.dispatch_log  — audit of every vendor email sent/drafted
  log_id, incident_id INT (FK), action TEXT, mode TEXT,
  to_email TEXT, subject TEXT, sent_at TIMESTAMP

=== om — v2 Storage Extensions ===
om.storage_registry  — battery energy storage systems per site
  storage_id, site_id INT (FK), project_co TEXT,
  nameplate_kw REAL, nameplate_kwh REAL,
  chemistry TEXT, oem TEXT, model TEXT,
  install_date DATE, warranty_end DATE,
  status TEXT (active|maintenance|decommissioned)

om.bess_daily_summary  — daily storage performance
  id, storage_id INT (FK), report_date DATE,
  charge_kwh REAL, discharge_kwh REAL,
  round_trip_efficiency REAL, cycles REAL,
  peak_shaved_kw REAL, revenue_usd REAL

om.physical_sites  — physical-site identity under a legal entity
  physical_site_id, site_id INT (FK to site_registry = LEGAL ENTITY; one
  entity can own several physical sites, e.g. one LLC with 4 campuses), name TEXT,
  capacity_kw_dc REAL, latitude REAL, longitude REAL, timezone TEXT

om.monitoring_sources  — multi-OEM monitoring feed bindings per physical site
  id, site_id INT (FK, entity), physical_site_id INT (FK), provider TEXT
  (alsoenergy|solaredge|enphase|sma|tesla), external_site_id TEXT,
  credential_ref TEXT, priority INT (1 = primary feed), role TEXT
  (primary|crosscheck), active BOOLEAN

om.monitoring_devices  — the same physical device under each platform's ids
  device_map_id, physical_site_id INT (FK), inverter_id INT (FK, NULL for
  meters/BESS), provider TEXT, external_site_id TEXT,
  external_device_id TEXT, device_type TEXT, rated_kw REAL, active BOOLEAN

om.feed_discrepancy_daily  — second-feed disagreements (report-only)
  id, physical_site_id INT (FK, site-level row key), inverter_id INT (FK,
  nullable/informational), report_date DATE, discrepancy_class TEXT
  (value_delta|coverage_gap), primary_provider TEXT, primary_kwh REAL,
  secondary_provider TEXT, secondary_kwh REAL, delta_pct REAL

om.performance_baseline  — monthly P50/P90 production baselines
  id, site_id INT (FK), month INT,
  p50_kwh REAL, p90_kwh REAL, expected_pr REAL

om.performance_kpi_daily  — daily PR and yield gap tracking
  id, site_id INT (FK), report_date DATE,
  actual_kwh REAL, expected_kwh REAL,
  performance_ratio REAL, availability_pct REAL,
  yield_gap_kwh REAL, yield_gap_usd REAL

om.alert_correlation_log  — AI false-positive reduction for alerts
  id, ae_site_name TEXT, report_date DATE,
  inverter_count_affected INT, site_inverter_count INT,
  uniform_drop_pct REAL, classification TEXT,
  confidence REAL, suppressed BOOLEAN, incident_id INT

om.sla_targets  — vendor SLA response/resolution targets
  sla_id, vendor_id INT (FK), contract_ref INT,
  priority TEXT, response_hours REAL,
  arrival_hours REAL, resolution_hours REAL

om.technicians  — crew/technician roster with skills
  technician_id, vendor_id INT (FK), name TEXT,
  email TEXT, phone TEXT, skills JSONB,
  certifications JSONB, home_lat REAL, home_lon REAL, active BOOLEAN

om.parts_inventory  — spare parts tracking
  part_id, sku TEXT, name TEXT, category TEXT,
  qty_on_hand INT, reorder_point INT,
  location TEXT, unit_cost REAL

om.equipment_warranty  — warranty tracking per asset
  id, asset_kind TEXT, asset_ref INT,
  serial_number TEXT, oem TEXT,
  warranty_start DATE, warranty_end DATE, terms_ref INT

om.pm_templates  — preventive maintenance templates
  pm_id, name TEXT, applies_to TEXT,
  cadence_months INT, checklist JSONB

om.pm_work_orders  — PM work orders generated from templates
  pm_wo_id, pm_id INT (FK), site_id INT (FK),
  due_date DATE, status TEXT,
  completed_at DATE, incident_id INT (FK)

om.ppa_rate_schedule  — PPA rate schedules with escalators/TOU/tiers
  rate_id, project_co TEXT, effective_date DATE,
  structure TEXT (flat|escalator|tiered|tou|demand),
  base_rate_per_kwh REAL, escalator_pct REAL, escalator_anniversary TEXT,
  tou_periods JSONB, tiers JSONB, demand_charge_per_kw REAL,
  floor_rate REAL, ceiling_rate REAL

om.billing_adjustments  — curtailment and availability billing adjustments
  adj_id, project_co TEXT, period TEXT (YYYY-MM),
  adj_type TEXT (curtailment|deemed_generation|availability|true_up),
  kwh_delta REAL, amount_usd REAL, basis TEXT, source_ref TEXT, approved BOOLEAN

om.tariff_schedule  — utility tariff/time-of-use schedules
  tariff_id, project_co TEXT, utility TEXT, effective_date DATE,
  season TEXT, tou_periods JSONB,
  demand_charge_per_kw REAL, export_rate_per_kwh REAL

om.dispatch_recommendation  — BESS dispatch optimization
  rec_id, storage_id INT (FK), interval_start TIMESTAMP,
  action TEXT (charge|discharge|hold), target_soc_pct REAL,
  est_value_usd REAL, value_stack JSONB, basis TEXT, realized_value_usd REAL

om.market_price_daily  — daily CAISO day-ahead LMP averages, for PPA benchmarking
  id, node TEXT (e.g. DLAP_PGAE-APND), price_date DATE, market_run TEXT (DAM),
  avg_lmp_flat REAL ($/MWh, plain 24h mean),
  avg_lmp_solar REAL ($/MWh, mean over HE8-18 — use THIS to benchmark a solar
    PPA rate; the flat mean runs ~20-28% higher because CAISO peaks after dark),
  min_lmp REAL, max_lmp REAL, hours_counted INT, source TEXT
  Covers CAISO only: PG&E and SCE territory. MISO-territory and Puerto Rico
  (no ISO) sites have no rows and never will.

om.storage_warranty_status  — BESS degradation warranty tracking
  id, storage_id INT (FK), check_date DATE,
  actual_soh_pct REAL, warranted_soh_pct REAL,
  breach BOOLEAN, notes TEXT

=== office_manager — v2 Extensions ===
office_manager.contracts  — unified contract ledger
  contract_id, counterparty TEXT, contract_type TEXT,
  project_co TEXT, start_date DATE, end_date DATE,
  key_dates JSONB, terms JSONB, document_ref TEXT

office_manager.report_packs  — lender/investor report archive
  id, project_co TEXT, pack_type TEXT,
  period TEXT, file_path TEXT,
  generated_at TIMESTAMP, generated_by TEXT

office_manager.budget  — annual/monthly budget per entity + line item
  id, project_co TEXT, budget_year INT, line_item TEXT,
  period_month INT (null=annual), amount REAL, notes TEXT

office_manager.cost_allocation_rules  — cost split rules across entities
  rule_id, source_cost_type TEXT, method TEXT (by_kw|by_site_count|by_revenue|fixed_pct),
  weights JSONB ({project_co: pct}), active BOOLEAN

=== finance — Capital Finance (finance_db) ===
finance.debt_instruments  — debt facility register
  id, project_co TEXT, lender TEXT,
  facility_type TEXT (term_loan|revolver|bridge),
  principal REAL, rate_pct REAL, rate_type TEXT (fixed|floating),
  maturity_date DATE, payment_frequency TEXT,
  day_count TEXT, status TEXT (active|repaid|defaulted)

finance.debt_schedule  — amortization schedule per instrument
  id, instrument_id INT (FK), payment_date DATE,
  beginning_balance REAL, principal_payment REAL,
  interest_payment REAL, ending_balance REAL,
  actual_payment REAL, paid_date DATE

finance.tax_equity_partnerships  — tax-equity flip structures
  id, project_co TEXT, investor_name TEXT,
  structure_type TEXT (partnership_flip|sale_leaseback|inverted_lease),
  flip_date DATE, investor_share_pct REAL,
  sponsor_share_pct REAL, itc_pct REAL,
  status TEXT (active|flipped|exited)

finance.te_allocations  — tax-equity income/loss allocations
  id, partnership_id INT (FK), tax_year INT,
  investor_alloc_pct REAL, sponsor_alloc_pct REAL,
  investor_alloc_amount REAL, sponsor_alloc_amount REAL

finance.te_capital_accounts  — tax-equity capital account tracking
  id, partnership_id INT (FK), as_of_date DATE,
  investor_balance REAL, sponsor_balance REAL,
  contributions_ytd REAL, distributions_ytd REAL

finance.sale_leasebacks  — sale-leaseback transactions
  id, project_co TEXT, lessor TEXT,
  sale_price REAL, lease_payment_monthly REAL,
  lease_term_years REAL, ebo_date DATE,
  ebo_price REAL, status TEXT (active|exercised|expired)

finance.slb_schedule  — sale-leaseback payment schedule
  id, slb_id INT (FK), payment_date DATE,
  payment_amount REAL, principal_portion REAL,
  interest_portion REAL, remaining_balance REAL

finance.covenants  — debt covenant definitions and tests
  id, instrument_id INT (FK), covenant_type TEXT,
  threshold REAL, measurement_freq TEXT,
  description TEXT

finance.dscr_results  — DSCR/CFADS calculation results
  id, project_co TEXT, period_start DATE, period_end DATE,
  cfads REAL, debt_service REAL,
  dscr REAL, covenant_id INT (FK),
  pass BOOLEAN, calculated_at TIMESTAMP

finance.reserve_accounts  — debt service reserve accounts
  id, project_co TEXT, instrument_id INT (FK),
  reserve_type TEXT (dsra|lc|m&a|tax),
  target_balance REAL, current_balance REAL

finance.reserve_balances  — reserve account balance history
  id, reserve_id INT (FK), as_of_date DATE,
  balance REAL, contribution REAL, withdrawal REAL, interest_earned REAL

finance.rec_ledger  — REC/SREC issuance and retirement tracking
  id, project_co TEXT, vintage_month TEXT,
  mwh_generated REAL, rec_type TEXT,
  certificates REAL, status TEXT,
  price_per_cert REAL, proceeds_usd REAL, registry_ref TEXT

finance.depreciation_schedule  — MACRS/ITC depreciation by year
  dep_id, project_co TEXT, asset_type TEXT (macrs_5yr|macrs_7yr|sl|itc_basis),
  basis_amount REAL, year INT, dep_expense REAL, accumulated REAL

finance.environmental_assets  — REC/SREC/ITC/MACRS environmental assets
  asset_id, project_co TEXT, asset_type TEXT (rec|srec|itc|macrs),
  vintage_year INT, quantity REAL, unit_price REAL,
  status TEXT (pending|certified|sold|claimed), registry TEXT, retirement_date DATE

