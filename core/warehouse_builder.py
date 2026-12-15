"""
Cloud SQL Warehouse Builder
===========================================
Reads from Cloud SQL agent databases (om_db, ar_db, ap_db) and materializes
cross-database joins into warehouse tables inside office_manager_db.

Tables built:
  dim_llc          — master LLC dimension (from om.site_registry)
  fact_ppa_revenue — monthly PPA invoices (from ar.ppa_invoices)
  fact_om_costs    — O&M vendor costs by LLC + month (from om.invoice_history)
  fact_ap_invoices — vendor AP payables (from ap.invoices)
  fact_ar_matches  — invoice reconciliation status (from ar.ar_matches + ppa_invoices)
  fact_incidents   — equipment faults + revenue impact (from om.incident_tracker)
  monthly_pnl      — PPA revenue vs O&M cost net by LLC + month (joined)
  site_summary     — per-LLC system size, rate, cumulative revenue, total cost

Run:  python office_manager.py warehouse build
"""

from __future__ import annotations

import structlog
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db.connection import get_connection

logger = structlog.get_logger(__name__)

WAREHOUSE_TABLES = [
    "dim_llc", "fact_ppa_revenue", "fact_om_costs",
    "fact_ap_invoices", "fact_ar_matches", "fact_incidents",
    "monthly_pnl", "site_summary",
    "fact_dscr", "fact_tax_equity", "fact_storage", "fact_budget_variance",
]

class WarehouseBuilder:

    # DDL applied via _ensure_schema() at the start of each build.
    # Authoritative PostgreSQL copy lives in db/schema_postgres.sql.
    _DDL = [
        """CREATE TABLE IF NOT EXISTS dim_llc (
            project_co         TEXT PRIMARY KEY,
            short_name       TEXT,
            customer         TEXT,
            region           TEXT,
            system_kw_dc     DOUBLE PRECISION,
            ppa_rate_per_kwh DOUBLE PRECISION,
            portfolio        TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS fact_ppa_revenue (
            id             INTEGER PRIMARY KEY,
            project_co       TEXT,
            customer       TEXT,
            invoice_month  INTEGER,
            invoice_year   INTEGER,
            period_text    TEXT,
            total_amount   DOUBLE PRECISION,
            kwh_usage      DOUBLE PRECISION,
            effective_rate DOUBLE PRECISION,
            parse_status   TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS fact_om_costs (
            id            INTEGER PRIMARY KEY,
            project_co      TEXT,
            vendor_name   TEXT,
            cost_type     TEXT,
            invoice_date  TEXT,
            invoice_month INTEGER,
            invoice_year  INTEGER,
            amount_usd    DOUBLE PRECISION,
            notes         TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS fact_ap_invoices (
            id           INTEGER PRIMARY KEY,
            vendor_name  TEXT,
            project_co     TEXT,
            invoice_date TEXT,
            due_date     TEXT,
            amount_due   DOUBLE PRECISION,
            currency     TEXT,
            description  TEXT,
            status       TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS fact_ar_matches (
            id               INTEGER PRIMARY KEY,
            project_co         TEXT,
            invoice_month    INTEGER,
            invoice_year     INTEGER,
            invoice_amount   DOUBLE PRECISION,
            match_status     TEXT,
            match_confidence DOUBLE PRECISION,
            amount_delta     DOUBLE PRECISION,
            days_to_payment  INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS fact_incidents (
            id                       INTEGER PRIMARY KEY,
            ae_site_name             TEXT,
            project_co                 TEXT,
            ae_inverter_name         TEXT,
            fault_type               TEXT,
            status                   TEXT,
            priority                 TEXT,
            detected_at              TEXT,
            resolved_at              TEXT,
            daily_revenue_loss_usd   DOUBLE PRECISION,
            revenue_at_risk_7day_usd DOUBLE PRECISION
        )""",
        """CREATE TABLE IF NOT EXISTS monthly_pnl (
            project_co      TEXT,
            invoice_year  INTEGER,
            invoice_month INTEGER,
            ppa_revenue   DOUBLE PRECISION,
            kwh_usage     DOUBLE PRECISION,
            om_cost       DOUBLE PRECISION,
            net_income    DOUBLE PRECISION,
            PRIMARY KEY (project_co, invoice_year, invoice_month)
        )""",
        """CREATE TABLE IF NOT EXISTS site_summary (
            project_co            TEXT PRIMARY KEY,
            short_name          TEXT,
            customer            TEXT,
            system_kw_dc        DOUBLE PRECISION,
            ppa_rate_per_kwh    DOUBLE PRECISION,
            total_ppa_revenue   DOUBLE PRECISION,
            total_kwh           DOUBLE PRECISION,
            total_om_cost       DOUBLE PRECISION,
            total_ap_amount     DOUBLE PRECISION,
            net_lifetime_income DOUBLE PRECISION,
            invoice_count       INTEGER,
            open_incidents      INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS _warehouse_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS fact_dscr (
            id            SERIAL PRIMARY KEY,
            project_co      TEXT NOT NULL,
            period_year   INTEGER,
            period_month  INTEGER,
            cfads         DOUBLE PRECISION,
            debt_service  DOUBLE PRECISION,
            dscr          DOUBLE PRECISION,
            covenant_min  DOUBLE PRECISION,
            breach        BOOLEAN,
            calculated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS fact_tax_equity (
            id             SERIAL PRIMARY KEY,
            project_co       TEXT NOT NULL,
            investor_name  TEXT,
            structure_type TEXT,
            investor_alloc DOUBLE PRECISION,
            sponsor_alloc  DOUBLE PRECISION,
            itc_captured   DOUBLE PRECISION,
            period         TEXT,
            calculated_at  TIMESTAMPTZ DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS fact_storage (
            id             SERIAL PRIMARY KEY,
            project_co       TEXT NOT NULL,
            report_date    DATE,
            charge_kwh     DOUBLE PRECISION,
            discharge_kwh  DOUBLE PRECISION,
            revenue_usd    DOUBLE PRECISION,
            cycles         DOUBLE PRECISION,
            round_trip_eff DOUBLE PRECISION,
            calculated_at  TIMESTAMPTZ DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS fact_budget_variance (
            id            SERIAL PRIMARY KEY,
            project_co      TEXT NOT NULL,
            fiscal_year   INTEGER,
            category      TEXT,
            budget_amount DOUBLE PRECISION,
            actual_amount DOUBLE PRECISION,
            variance      DOUBLE PRECISION,
            variance_pct  DOUBLE PRECISION,
            calculated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ]

    def __init__(self):
        pass

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _open_src(self, module: str):
        return get_connection(module)

    def _open_wh(self):
        return get_connection("office_manager")

    def _ensure_schema(self, wh):
        for ddl in self._DDL:
            wh.execute(ddl)

    def _truncate(self, wh, table: str):
        wh.execute(f"DELETE FROM {table}")

    @staticmethod
    def _rows_to_tuples(rows: list) -> list:
        """Convert RealDictRow rows to plain tuples."""
        if not rows:
            return []
        r0 = rows[0]
        if hasattr(r0, "values"):
            return [tuple(r.values()) for r in rows]
        return [tuple(r) for r in rows]

    # ── Per-table loaders ──────────────────────────────────────────────────────

    def _load_dim_llc(self, wh):
        with self._open_src("om") as src:
            rows = src.execute(
                "SELECT s.project_co, s.short_name, s.customer, s.region, "
                "s.system_kw_dc, s.ppa_rate_per_kwh, p.legal_name AS portfolio "
                "FROM site_registry s "
                "LEFT JOIN portfolios p ON p.portfolio_id = s.portfolio_id"
            ).fetchall()
        self._truncate(wh, "dim_llc")
        wh.executemany(
            "INSERT INTO dim_llc VALUES (%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("dim_llc: %d rows", len(rows))

    def _load_fact_ppa_revenue(self, wh):
        with self._open_src("ar") as src:
            rows = src.execute(
                "SELECT id, project_co, customer, invoice_month, invoice_year, "
                "invoice_period_text, total_amount, kwh_usage, effective_rate, parse_status "
                "FROM ppa_invoices"
            ).fetchall()
        self._truncate(wh, "fact_ppa_revenue")
        wh.executemany(
            "INSERT INTO fact_ppa_revenue VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_ppa_revenue: %d rows", len(rows))

    def _load_fact_om_costs(self, wh):
        with self._open_src("om") as src:
            raw = src.execute(
                "SELECT invoice_id, project_co, vendor_name, cost_type, "
                "invoice_date, amount_usd, notes "
                "FROM invoice_history WHERE invoice_date IS NOT NULL"
            ).fetchall()
        # Extract month/year in Python — avoids strftime() vs EXTRACT() dialect split
        rows = []
        for r in raw:
            try:
                d = datetime.fromisoformat(r["invoice_date"])
                rows.append((
                    r["invoice_id"], r["project_co"], r["vendor_name"],
                    r["cost_type"], r["invoice_date"], d.month, d.year,
                    r["amount_usd"], r["notes"],
                ))
            except (ValueError, TypeError):
                continue
        self._truncate(wh, "fact_om_costs")
        wh.executemany("INSERT INTO fact_om_costs VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)
        logger.info("fact_om_costs: %d rows", len(rows))

    def _load_fact_ap_invoices(self, wh):
        with self._open_src("ap") as src:
            rows = src.execute(
                "SELECT id, vendor_name, billed_to_llc, invoice_date, due_date, "
                "amount_due, currency, description, status FROM invoices"
            ).fetchall()
        self._truncate(wh, "fact_ap_invoices")
        wh.executemany(
            "INSERT INTO fact_ap_invoices VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_ap_invoices: %d rows", len(rows))

    def _load_fact_ar_matches(self, wh):
        with self._open_src("ar") as src:
            rows = src.execute(
                "SELECT m.id, p.project_co, p.invoice_month, p.invoice_year, "
                "p.total_amount, m.match_status, m.match_confidence, "
                "m.amount_delta, m.days_to_payment "
                "FROM ar_matches m JOIN ppa_invoices p ON m.invoice_id = p.id"
            ).fetchall()
        self._truncate(wh, "fact_ar_matches")
        wh.executemany(
            "INSERT INTO fact_ar_matches VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_ar_matches: %d rows", len(rows))

    def _load_fact_incidents(self, wh):
        with self._open_src("om") as src:
            rows = src.execute(
                "SELECT i.incident_id, i.ae_site_name, "
                "COALESCE(s.project_co, '') AS project_co, "
                "i.ae_inverter_name, i.fault_type, i.status, i.priority, "
                "i.detected_at, i.ae_normal_at, "
                "i.daily_revenue_loss_usd, i.revenue_at_risk_7day_usd "
                "FROM incident_tracker i "
                "LEFT JOIN LATERAL ("
                "    SELECT sr.project_co FROM inverter_registry ir2 "
                "    JOIN site_registry sr ON ir2.site_id = sr.site_id "
                "    WHERE ir2.ae_site_name = i.ae_site_name LIMIT 1"
                ") s ON true"
            ).fetchall()
        self._truncate(wh, "fact_incidents")
        wh.executemany(
            "INSERT INTO fact_incidents VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_incidents: %d rows", len(rows))

    def _build_monthly_pnl(self, wh):
        self._truncate(wh, "monthly_pnl")
        wh.execute("""
            INSERT INTO monthly_pnl
            SELECT
                r.project_co,
                r.invoice_year,
                r.invoice_month,
                SUM(r.total_amount)                           AS ppa_revenue,
                SUM(r.kwh_usage)                              AS kwh_usage,
                COALESCE(MAX(c.om_cost), 0)                        AS om_cost,
                SUM(r.total_amount) - COALESCE(MAX(c.om_cost), 0)  AS net_income
            FROM fact_ppa_revenue r
            LEFT JOIN (
                SELECT project_co, invoice_year, invoice_month, SUM(amount_usd) AS om_cost
                FROM fact_om_costs
                GROUP BY project_co, invoice_year, invoice_month
            ) c ON r.project_co     = c.project_co
               AND r.invoice_year  = c.invoice_year
               AND r.invoice_month = c.invoice_month
            GROUP BY r.project_co, r.invoice_year, r.invoice_month
        """)
        n = wh.execute("SELECT COUNT(*) AS n FROM monthly_pnl").fetchone()["n"]
        logger.info("monthly_pnl: %d rows", n)

    def _load_fact_dscr(self, wh):
        with self._open_src("finance") as src:
            rows = src.execute(
                "SELECT d.id, d.project_co, d.period_year, d.period_month, "
                "d.cfads, d.debt_service, d.dscr, d.covenant_min, d.breach, d.calculated_at "
                "FROM dscr_results d ORDER BY d.project_co, d.period_year, d.period_month"
            ).fetchall()
        self._truncate(wh, "fact_dscr")
        wh.executemany(
            "INSERT INTO fact_dscr (id, project_co, period_year, period_month, "
            "cfads, debt_service, dscr, covenant_min, breach, calculated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_dscr: %d rows", len(rows))

    def _load_fact_tax_equity(self, wh):
        with self._open_src("finance") as src:
            rows = src.execute(
                "SELECT a.id, p.project_co, p.investor_name, p.structure_type, "
                "a.cash_dist_te, a.cash_dist_sponsor, a.itc_allocated, "
                "a.period_year::text, NOW() "
                "FROM te_allocations a "
                "JOIN tax_equity_partnerships p ON a.partnership_id = p.partnership_id"
            ).fetchall()
        self._truncate(wh, "fact_tax_equity")
        wh.executemany(
            "INSERT INTO fact_tax_equity (id, project_co, investor_name, structure_type, "
            "investor_alloc, sponsor_alloc, itc_captured, period, calculated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_tax_equity: %d rows", len(rows))

    def _load_fact_storage(self, wh):
        with self._open_src("om") as src:
            rows = src.execute(
                "SELECT b.id, r.project_co, b.report_date, "
                "b.charge_kwh, b.discharge_kwh, b.revenue_usd, "
                "b.cycles, b.round_trip_efficiency, NOW() "
                "FROM bess_daily_summary b "
                "JOIN storage_registry r ON b.storage_id = r.storage_id"
            ).fetchall()
        self._truncate(wh, "fact_storage")
        wh.executemany(
            "INSERT INTO fact_storage (id, project_co, report_date, charge_kwh, discharge_kwh, "
            "revenue_usd, cycles, round_trip_eff, calculated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            self._rows_to_tuples(rows),
        )
        logger.info("fact_storage: %d rows", len(rows))

    def _load_fact_budget_variance(self, wh):
        with self._open_src("office_manager") as src:
            budget_rows = src.execute(
                "SELECT project_co, budget_year, line_item, SUM(amount) AS budget_amount "
                "FROM budget GROUP BY project_co, budget_year, line_item"
            ).fetchall()
        with self._open_src("om") as src:
            actual_rows = src.execute(
                "SELECT project_co, year AS budget_year, cost_type AS line_item, "
                "SUM(amount_usd) AS actual_amount "
                "FROM invoice_history WHERE year IS NOT NULL "
                "GROUP BY project_co, year, cost_type"
            ).fetchall()

        budget_map: dict = {}
        for r in budget_rows:
            k = (r["project_co"], r["budget_year"], r["line_item"])
            budget_map[k] = r["budget_amount"]
        actual_map: dict = {}
        for r in actual_rows:
            k = (r["project_co"], r["budget_year"], r["line_item"])
            actual_map[k] = r["actual_amount"]

        keys = set(budget_map) | set(actual_map)
        rows = []
        for llc, yr, cat in sorted(keys):
            bamt = budget_map.get((llc, yr, cat), 0.0) or 0.0
            aamt = actual_map.get((llc, yr, cat), 0.0) or 0.0
            var = aamt - bamt
            pct = (var / bamt * 100) if bamt else None
            rows.append((llc, yr, cat, bamt, aamt, var, pct))

        self._truncate(wh, "fact_budget_variance")
        wh.executemany(
            "INSERT INTO fact_budget_variance (project_co, fiscal_year, category, "
            "budget_amount, actual_amount, variance, variance_pct, calculated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())",
            rows,
        )
        logger.info("fact_budget_variance: %d rows", len(rows))

    def _build_site_summary(self, wh):
        self._truncate(wh, "site_summary")
        wh.execute("""
            INSERT INTO site_summary
            SELECT
                d.project_co,
                d.short_name,
                d.customer,
                d.system_kw_dc,
                d.ppa_rate_per_kwh,
                COALESCE(rev.total_revenue, 0)                               AS total_ppa_revenue,
                COALESCE(rev.total_kwh, 0)                                   AS total_kwh,
                COALESCE(omc.total_cost, 0)                                  AS total_om_cost,
                COALESCE(ap.total_ap, 0)                                     AS total_ap_amount,
                COALESCE(rev.total_revenue, 0) - COALESCE(omc.total_cost, 0) AS net_lifetime_income,
                COALESCE(rev.invoice_count, 0)                               AS invoice_count,
                COALESCE(inc.open_count, 0)                                  AS open_incidents
            FROM dim_llc d
            LEFT JOIN (
                SELECT project_co,
                       SUM(total_amount) AS total_revenue,
                       SUM(kwh_usage)    AS total_kwh,
                       COUNT(*)          AS invoice_count
                FROM fact_ppa_revenue GROUP BY project_co
            ) rev ON d.project_co = rev.project_co
            LEFT JOIN (
                SELECT project_co, SUM(amount_usd) AS total_cost
                FROM fact_om_costs GROUP BY project_co
            ) omc ON d.project_co = omc.project_co
            LEFT JOIN (
                SELECT project_co, SUM(amount_due) AS total_ap
                FROM fact_ap_invoices GROUP BY project_co
            ) ap ON d.project_co = ap.project_co
            LEFT JOIN (
                SELECT project_co, COUNT(*) AS open_count
                FROM fact_incidents
                WHERE status NOT IN ('RESOLVED', 'CLOSED')
                GROUP BY project_co
            ) inc ON d.project_co = inc.project_co
        """)
        n = wh.execute("SELECT COUNT(*) AS n FROM site_summary").fetchone()["n"]
        logger.info("site_summary: %d rows", n)

    # ── Public API ─────────────────────────────────────────────────────────────

    def build(self) -> dict:
        """Build (or refresh) warehouse tables in office_manager_db. Returns summary dict."""
        started = datetime.now()
        report = {"started": started.isoformat(), "tables": {}, "errors": []}

        with self._open_wh() as wh:
            self._ensure_schema(wh)

            steps = [
                ("dim_llc",               self._load_dim_llc),
                ("fact_ppa_revenue",      self._load_fact_ppa_revenue),
                ("fact_om_costs",         self._load_fact_om_costs),
                ("fact_ap_invoices",      self._load_fact_ap_invoices),
                ("fact_ar_matches",       self._load_fact_ar_matches),
                ("fact_incidents",        self._load_fact_incidents),
                ("monthly_pnl",           self._build_monthly_pnl),
                ("site_summary",          self._build_site_summary),
                ("fact_dscr",             self._load_fact_dscr),
                ("fact_tax_equity",       self._load_fact_tax_equity),
                ("fact_storage",          self._load_fact_storage),
                ("fact_budget_variance",  self._load_fact_budget_variance),
            ]

            for table, fn in steps:
                try:
                    fn(wh)
                    n = wh.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                    report["tables"][table] = n
                except Exception as e:
                    logger.error("Failed to build %s: %s", table, e)
                    report["errors"].append(f"{table}: {e}")

            wh.execute(
                "INSERT INTO _warehouse_meta (key, value) VALUES (%s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                ("last_built", started.isoformat()),
            )
            # CompatibleConnection context manager commits on clean exit

        report["duration_secs"] = (datetime.now() - started).total_seconds()
        return report

    def last_built(self) -> str | None:
        """Return ISO timestamp of last successful build, or None."""
        try:
            with self._open_wh() as wh:
                row = wh.execute(
                    "SELECT value FROM _warehouse_meta WHERE key = %s", ("last_built",)
                ).fetchone()
                return row["value"] if row else None
        except Exception:
            return None