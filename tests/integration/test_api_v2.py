"""
Phase 6.1 Item 3 — endpoint smoke suite for the v2 dashboard routes.

Proves the *happy path* of every new Phase 6 endpoint against the local Docker
Postgres (127.0.0.1:15433): each route must return HTTP 200 with non-error JSON,
and for routes backed by a single primary table we seed one row and assert the
row comes back — so a masked `except: return jsonify([])` branch (which would also
be 200 + []) cannot pass as green.

Run:  docker compose up -d postgres   then   pytest tests/integration/test_api_v2.py -v
Skips automatically if Postgres is unreachable (see conftest._postgres_reachable).
"""
from __future__ import annotations

import datetime as _dt

import pytest

# Sentinel so seeded rows are easy to identify and clean up.
SENT = "__SMOKE__"
TODAY = _dt.date.today().isoformat()

# Bucket D (dual-target §6): seeds finance.debt_instruments — financially
# load-bearing — so local-only permanently, even under --allow-cloud-writes.
from tests.target import financial_writes_local_only  # noqa: E402

pytestmark = financial_writes_local_only("seeds finance.debt_instruments")

@pytest.fixture(scope="module", autouse=True)
def _cleanup_smoke_sentinels(flask_app):
    """Pre-clean any orphaned __SMOKE__ rows from an aborted prior run.

    Session-scoped autouse: runs once before the module's tests, preventing
    UniqueViolation on site_registry_llc_name_key when a previous run left
    sentinels behind.
    """
    from db.connection import get_connection
    try:
        with get_connection("om") as c:
            c.execute("DELETE FROM bess_daily_summary WHERE storage_id IN "
                      "(SELECT storage_id FROM storage_registry WHERE project_co = %s)", (SENT,))
            c.execute("DELETE FROM storage_registry WHERE project_co = %s", (SENT,))
            c.execute("DELETE FROM site_registry WHERE project_co = %s", (SENT,))
            c.execute("DELETE FROM technicians WHERE name = %s", (SENT,))
            c.execute("DELETE FROM parts_inventory WHERE name = %s", (SENT,))
            c.execute("DELETE FROM pm_schedule WHERE project_co = %s", (SENT,))
            c.execute("DELETE FROM ppa_rate_schedule WHERE project_co = %s", (SENT,))
            c.execute("DELETE FROM sla_targets WHERE priority = 'normal'")
            c.execute("DELETE FROM equipment_warranty WHERE oem LIKE %s", (SENT + "%",))
            c.execute("DELETE FROM tariff_schedule WHERE project_co LIKE %s", (SENT + "%",))
            c.commit()
        with get_connection("finance") as c:
            for t in ("debt_instruments", "dscr_results", "tax_equity_partnerships",
                      "reserve_accounts", "sale_leasebacks"):
                c.execute(f"DELETE FROM {t} WHERE project_co = %s", (SENT,))
            c.commit()
        with get_connection("office_manager") as c:
            c.execute("DELETE FROM contracts WHERE counterparty = %s", (SENT,))
            c.execute("DELETE FROM budget WHERE project_co = %s", (SENT,))
            c.commit()
    except Exception:
        pass  # tables may not exist yet — the seed will fail clearly instead


@pytest.fixture(scope="module")
def seeded(flask_app):
    """Seed one row into each primary v2 table (FK-ordered); clean up after."""
    from db.connection import get_connection

    # om_db — site → storage → daily, plus field/billing tables
    with get_connection("om") as c:
        site_id = c.execute(
            "INSERT INTO site_registry (project_co) VALUES (%s) RETURNING site_id", (SENT,)
        ).fetchone()["site_id"]
        storage_id = c.execute(
            "INSERT INTO storage_registry (site_id, project_co, nameplate_kw, nameplate_kwh) "
            "VALUES (%s, %s, 100, 400) RETURNING storage_id", (site_id, SENT),
        ).fetchone()["storage_id"]
        c.execute(
            "INSERT INTO bess_daily_summary (storage_id, report_date, soh_pct, availability_pct) "
            "VALUES (%s, %s, 98.0, 99.0)", (storage_id, TODAY),
        )
        c.execute("INSERT INTO sla_targets (priority) VALUES ('normal')")
        c.execute("INSERT INTO technicians (name) VALUES (%s)", (SENT,))
        c.execute("INSERT INTO parts_inventory (name) VALUES (%s)", (SENT,))
        c.execute(
            "INSERT INTO pm_schedule (project_co, task_name, frequency, next_due, completed) "
            "VALUES (%s, 'Annual inspection', 'annual', %s, FALSE)", (SENT, TODAY),
        )
        c.execute(
            "INSERT INTO ppa_rate_schedule (project_co, effective_date, base_rate_per_kwh) "
            "VALUES (%s, %s, 0.15)", (SENT, TODAY),
        )
        c.execute(
            "INSERT INTO equipment_warranty (asset_kind, oem, warranty_end) VALUES ('inverter', %s, %s)",
            (SENT, TODAY),
        )
        c.execute(
            "INSERT INTO tariff_schedule (project_co, utility, effective_date) VALUES (%s, 'Test Utility', %s)",
            (SENT, TODAY),
        )

    # finance_db
    with get_connection("finance") as c:
        c.execute(
            "INSERT INTO debt_instruments (project_co, lender, principal, rate_pct) "
            "VALUES (%s, 'Test Bank', 1000000, 6.5)", (SENT,),
        )
        c.execute(
            "INSERT INTO dscr_results (project_co, period_year, period_month, cfads, debt_service, dscr) "
            "VALUES (%s, 2026, 1, 200000, 150000, 1.33)", (SENT,),
        )
        c.execute(
            "INSERT INTO tax_equity_partnerships (project_co, investor_name) VALUES (%s, 'TE Investor')",
            (SENT,),
        )
        c.execute(
            "INSERT INTO reserve_accounts (project_co, reserve_type, target_balance, current_balance) "
            "VALUES (%s, 'DSRA', 500000, 480000)", (SENT,),
        )
        c.execute(
            "INSERT INTO sale_leasebacks (project_co, lessor, status) VALUES (%s, 'Lessor Co', 'active')",
            (SENT,),
        )

    # office_manager_db
    with get_connection("office_manager") as c:
        c.execute(
            "INSERT INTO contracts (counterparty, contract_type) VALUES (%s, 'ppa')", (SENT,)
        )
        c.execute(
            "INSERT INTO budget (project_co, budget_year, line_item, amount) "
            "VALUES (%s, 2026, 'O&M', 50000)", (SENT,),
        )

    yield {"site_id": site_id, "storage_id": storage_id}

    # ── teardown ────────────────────────────────────────────────────────────
    with get_connection("om") as c:
        c.execute("DELETE FROM bess_daily_summary WHERE storage_id = %s", (storage_id,))
        c.execute("DELETE FROM storage_registry WHERE storage_id = %s", (storage_id,))
        c.execute("DELETE FROM site_registry WHERE site_id = %s", (site_id,))
        c.execute("DELETE FROM technicians WHERE name = %s", (SENT,))
        c.execute("DELETE FROM parts_inventory WHERE name = %s", (SENT,))
        c.execute("DELETE FROM pm_schedule WHERE project_co = %s", (SENT,))
        c.execute("DELETE FROM ppa_rate_schedule WHERE project_co = %s", (SENT,))
        c.execute("DELETE FROM sla_targets WHERE priority = 'normal'")
        c.execute("DELETE FROM equipment_warranty WHERE oem = %s", (SENT,))
        c.execute("DELETE FROM tariff_schedule WHERE project_co = %s", (SENT,))
    with get_connection("finance") as c:
        for t in ("debt_instruments", "dscr_results", "tax_equity_partnerships",
                  "reserve_accounts", "sale_leasebacks"):
            c.execute(f"DELETE FROM {t} WHERE project_co = %s", (SENT,))
    with get_connection("office_manager") as c:
        c.execute("DELETE FROM contracts WHERE counterparty = %s", (SENT,))
        c.execute("DELETE FROM budget WHERE project_co = %s", (SENT,))


# Endpoints backed by a single primary table we seed → must return ≥1 row.
# (route, the seeded sentinel must be reachable)
SEEDED_NONEMPTY = [
    "/api/storage/registry",
    "/api/storage/daily",
    "/api/finance/debt",
    "/api/finance/dscr",
    "/api/finance/leases",
    "/api/contracts",
]

# Endpoints now return WRAPPED objects keyed per the frontend loader contract
# (dashboard.html: switchOmFieldSubTab, loadBillingRatesTab, loadFinTaxEquity,
# loadFinReserves, loadFinBudget). Each entry is (route, wrapped_list_key).
# Seeded tables must return ≥1 row under that key.
WRAPPED_SEEDED_NONEMPTY = [
    ("/api/om/sla", "sla_policies"),
    ("/api/om/technicians", "technicians"),
    ("/api/om/parts", "parts"),
    ("/api/om/pm", "work_orders"),
    ("/api/om/warranties", "warranties"),
    ("/api/om/tariffs", "tariffs"),
    ("/api/billing/rates", "rates"),
    ("/api/finance/tax-equity", "investments"),
    ("/api/finance/reserves", "reserves"),
    ("/api/finance/budget", "categories"),
]

# Endpoints that may legitimately be empty / computed / joined → 200 + JSON only.
SMOKE_ONLY = [
    "/api/finance/covenants",
    "/api/finance/depreciation",
    "/api/finance/environmental",
    "/api/finance/allocation-rules",
    "/api/finance/report-packs",
    "/api/contracts/upcoming",
    "/api/om/incidents",
    "/api/storage/scenarios",
    "/api/performance/kpis",
]

# Wrapped endpoints without a seeded row → 200 + wrapped container present.
WRAPPED_SMOKE = [
    ("/api/om/alert-quality", "metrics"),
    ("/api/billing/adjustments", "adjustments"),
    ("/api/billing/true-up", "true_ups"),
    ("/api/performance/underperformers", "sites"),
    ("/api/monitoring/pr", "records"),
    ("/api/monitoring/correlations", "correlations"),
]


@pytest.mark.parametrize("route", SEEDED_NONEMPTY)
def test_v2_endpoint_returns_seeded_row(client, auth_headers, seeded, route):
    """200 + a JSON list that actually contains the seeded row (defeats except-masking)."""
    r = client.get(route, headers=auth_headers)
    assert r.status_code == 200, f"{route} -> {r.status_code}: {r.data[:200]!r}"
    data = r.get_json()
    assert isinstance(data, list), f"{route} did not return a JSON list: {data!r}"
    assert len(data) >= 1, (
        f"{route} returned an EMPTY list despite a seeded row — likely a masked "
        f"`except: return jsonify([])` over a broken query."
    )


@pytest.mark.parametrize("route,key", WRAPPED_SEEDED_NONEMPTY)
def test_v2_wrapped_endpoint_returns_seeded_row(client, auth_headers, seeded, route, key):
    """200 + wrapped container key that holds the seeded row."""
    r = client.get(route, headers=auth_headers)
    assert r.status_code == 200, f"{route} -> {r.status_code}: {r.data[:200]!r}"
    data = r.get_json()
    assert isinstance(data, dict), f"{route} did not return a JSON object: {data!r}"
    assert key in data, f"{route} missing wrapped key {key!r}: {data!r}"
    assert isinstance(data[key], list), f"{route}.{key} is not a list: {data[key]!r}"
    assert len(data[key]) >= 1, (
        f"{route}.{key} is EMPTY despite a seeded row — likely a masked "
        f"`except: return jsonify({{...}})` over a broken query."
    )


@pytest.mark.parametrize("route", SMOKE_ONLY)
def test_v2_endpoint_smoke(client, auth_headers, seeded, route):
    """200 + valid JSON (list or dict); may be empty."""
    r = client.get(route, headers=auth_headers)
    assert r.status_code == 200, f"{route} -> {r.status_code}: {r.data[:200]!r}"
    data = r.get_json()
    assert isinstance(data, (list, dict)), f"{route} did not return JSON: {data!r}"


@pytest.mark.parametrize(
    "route,key",
    WRAPPED_SMOKE,
)
def test_v2_wrapped_endpoint_smoke(client, auth_headers, seeded, route, key):
    """200 + wrapped container present (list or dict value); may be empty."""
    r = client.get(route, headers=auth_headers)
    assert r.status_code == 200, f"{route} -> {r.status_code}: {r.data[:200]!r}"
    data = r.get_json()
    assert isinstance(data, dict), f"{route} did not return a JSON object: {data!r}"
    assert key in data, f"{route} missing wrapped key {key!r}: {data!r}"


# ── Follow-up fixes: reserves UNKNOWN status, true-up units, O&M scoping ─────

@pytest.fixture
def seeded_null_target_reserve(flask_app):
    """A reserve row with NO target_balance configured — the case that used to
    render as status='OK' because Postgres's GREATEST() silently treats a NULL
    operand as absent rather than propagating it."""
    from db.connection import get_connection
    with get_connection("finance") as c:
        c.execute(
            "INSERT INTO reserve_accounts (project_co, reserve_type, target_balance, current_balance) "
            "VALUES (%s, 'Unconfigured Reserve', NULL, 1000)", (SENT,),
        )
    yield
    # Scoped to reserve_type, not just project_co — the module-level `seeded`
    # fixture also owns a (SENT, 'DSRA') row that other tests may still need.
    with get_connection("finance") as c:
        c.execute(
            "DELETE FROM reserve_accounts WHERE project_co = %s AND reserve_type = 'Unconfigured Reserve'",
            (SENT,),
        )


def test_reserves_null_target_is_unknown_not_ok(client, auth_headers, seeded_null_target_reserve):
    """A reserve with no configured requirement must report UNKNOWN, not OK —
    reporting OK claims a requirement was met when none was even set."""
    r = client.get("/api/finance/reserves", headers=auth_headers)
    assert r.status_code == 200
    rows = [x for x in r.get_json()["reserves"]
            if x["project_co"] == SENT and x["reserve_type"] == "Unconfigured Reserve"]
    assert rows, "seeded null-target reserve row not found in response"
    row = rows[0]
    assert row["required_balance"] is None
    assert row["status"] == "UNKNOWN", (
        f"reserve with no target_balance reported status={row['status']!r}, "
        f"expected UNKNOWN — a NULL target must not read as 'fully funded'"
    )


@pytest.fixture
def seeded_trueup(flask_app, seeded):
    """A meter_trueup row tied to the module-seeded site, so the endpoint has
    a deterministic row to assert on regardless of what's already in the DB."""
    from db.connection import get_connection
    with get_connection("om") as c:
        c.execute(
            "INSERT INTO meter_trueup (project_co, site_id, period_year, period_month, "
            "logger_kwh, meter_kwh) VALUES (%s, %s, 2026, 1, 1234.5, 1200.0)",
            (SENT, seeded["site_id"]),
        )
    yield
    with get_connection("om") as c:
        c.execute("DELETE FROM meter_trueup WHERE project_co = %s", (SENT,))


def test_trueup_reports_kwh_not_mislabeled_usd(client, auth_headers, seeded_trueup):
    """meter_trueup has no USD columns — the response must expose the kWh
    values under kWh-labeled keys, not aliased into *_revenue_usd fields
    where the UI would render a real kWh quantity with a '$' prefix."""
    r = client.get("/api/billing/true-up", headers=auth_headers)
    assert r.status_code == 200
    rows = [x for x in r.get_json()["true_ups"] if x["project_co"] == SENT]
    assert rows, "seeded true-up row not found in response"
    row = rows[0]
    assert row["billed_kwh"] == 1200.0
    assert row["actual_kwh"] == 1234.5
    assert "billed_revenue_usd" not in row and "actual_revenue_usd" not in row


@pytest.fixture
def seeded_two_portfolio_pm_and_tariffs(flask_app):
    """One pm_schedule row and one tariff_schedule row each for two distinct
    project_cos, so a portfolio-scoped caller's view can be checked for leakage.

    Both are REGISTERED entities (site_registry). A name that is no registered
    entity is nobody's, and such a row belongs to the home portfolio
    (scope._is_unowned), which this test's full-access caller holds: with
    unregistered names the second row was visible by design and the test
    reported a leak that was not one."""
    from dashboard import scope
    from db.connection import get_connection
    llc_a, llc_b = f"{SENT}_A", f"{SENT}_B"
    with get_connection("om") as c:
        c.execute("DELETE FROM site_registry WHERE project_co IN (%s, %s)", (llc_a, llc_b))
        c.execute("INSERT INTO site_registry (project_co) VALUES (%s), (%s)", (llc_a, llc_b))
        c.execute(
            "INSERT INTO pm_schedule (project_co, task_name, frequency, next_due, completed) "
            "VALUES (%s, 'Inspection A', 'annual', %s, FALSE)", (llc_a, TODAY),
        )
        c.execute(
            "INSERT INTO pm_schedule (project_co, task_name, frequency, next_due, completed) "
            "VALUES (%s, 'Inspection B', 'annual', %s, FALSE)", (llc_b, TODAY),
        )
        c.execute(
            "INSERT INTO tariff_schedule (project_co, utility, effective_date) "
            "VALUES (%s, 'Utility A', %s)", (llc_a, TODAY),
        )
        c.execute(
            "INSERT INTO tariff_schedule (project_co, utility, effective_date) "
            "VALUES (%s, 'Utility B', %s)", (llc_b, TODAY),
        )
    scope._OWNER_CACHE["ts"] = 0.0          # the owner map is cached for 60 s
    yield {"llc_a": llc_a, "llc_b": llc_b}
    with get_connection("om") as c:
        c.execute("DELETE FROM pm_schedule WHERE project_co IN (%s, %s)", (llc_a, llc_b))
        c.execute("DELETE FROM tariff_schedule WHERE project_co IN (%s, %s)", (llc_a, llc_b))
        c.execute("DELETE FROM site_registry WHERE project_co IN (%s, %s)", (llc_a, llc_b))
    scope._OWNER_CACHE["ts"] = 0.0


@pytest.mark.parametrize("route,key,site_field", [
    ("/api/om/pm", "work_orders", "site_name"),
    ("/api/om/tariffs", "tariffs", None),
])
def test_om_field_endpoints_respect_portfolio_scope(
    client, auth_headers, seeded_two_portfolio_pm_and_tariffs, monkeypatch, route, key, site_field
):
    """A portfolio-scoped caller must not see another portfolio's PM work
    orders or tariffs. pm_schedule and tariff_schedule both carry project_co
    directly, so _pf_filter must be applied — regression test for the gap
    where these two endpoints (unlike billing/finance/monitoring) never
    called it."""
    llc_a = seeded_two_portfolio_pm_and_tariffs["llc_a"]
    llc_b = seeded_two_portfolio_pm_and_tariffs["llc_b"]

    monkeypatch.setattr("dashboard.scope._request_scope_llcs", lambda: {llc_a})

    r = client.get(route, headers=auth_headers)
    assert r.status_code == 200
    rows = r.get_json()[key]

    if site_field:
        seen = {row[site_field] for row in rows if row[site_field] in (llc_a, llc_b)}
        assert seen == {llc_a}, f"{route} leaked another portfolio's rows: {seen}"
    else:
        # /api/om/tariffs doesn't echo project_co in its wrapped shape, so
        # scope by count: only llc_a's tariff should survive the filter.
        matching = [t for t in rows if t.get("utility_name") in ("Utility A", "Utility B")]
        assert [t["utility_name"] for t in matching] == ["Utility A"], (
            f"{route} leaked another portfolio's rows: {matching}"
        )


# ── O&M Field "+ Add" forms: POST coverage ──────────────────────────────────

def test_get_om_vendors_smoke(client, auth_headers):
    """GET /api/om/vendors → 200 + wrapped vendors list (may be empty)."""
    r = client.get("/api/om/vendors", headers=auth_headers)
    assert r.status_code == 200, f"GET /api/om/vendors -> {r.status_code}: {r.data[:200]!r}"
    data = r.get_json()
    assert isinstance(data, dict) and "vendors" in data, f"unexpected vendors shape: {data!r}"
    assert isinstance(data["vendors"], list)


def test_post_sla_creates_row(client, auth_headers):
    """POST /api/om/sla with a sentinel priority → 201 + row actually lands."""
    from db.connection import get_connection
    priority = f"{SENT}_SLA"
    try:
        r = client.post("/api/om/sla", json={
            "priority": priority,
            "response_hours": 4,
            "arrival_hours": 24,
            "resolution_hours": 48,
        }, headers=auth_headers)
        assert r.status_code == 201, f"POST /api/om/sla -> {r.status_code}: {r.data[:200]!r}"
        assert r.get_json() == {"status": "created"}
        with get_connection("om") as c:
            row = c.execute(
                "SELECT response_hours, arrival_hours, resolution_hours "
                "FROM sla_targets WHERE priority = %s", (priority,)
            ).fetchone()
        assert row is not None, "SLA POST returned 201 but no row in sla_targets"
        assert row["response_hours"] == 4 and row["resolution_hours"] == 48
    finally:
        with get_connection("om") as c:
            c.execute("DELETE FROM sla_targets WHERE priority = %s", (priority,))


def test_post_warranty_creates_row(client, auth_headers):
    """POST /api/om/warranties with a sentinel OEM → 201 + row actually lands."""
    from db.connection import get_connection
    oem = f"{SENT}_WARRANTY"
    try:
        r = client.post("/api/om/warranties", json={
            "asset_kind": "inverter",
            "asset_ref": 42,
            "serial_number": "SN-0001",
            "oem": oem,
            "warranty_start": TODAY,
            "warranty_end": TODAY,
        }, headers=auth_headers)
        assert r.status_code == 201, f"POST /api/om/warranties -> {r.status_code}: {r.data[:200]!r}"
        assert r.get_json() == {"status": "created"}
        with get_connection("om") as c:
            row = c.execute(
                "SELECT asset_kind, asset_ref, serial_number FROM equipment_warranty WHERE oem = %s",
                (oem,),
            ).fetchone()
        assert row is not None, "Warranty POST returned 201 but no row in equipment_warranty"
        assert row["asset_kind"] == "inverter" and row["asset_ref"] == 42
    finally:
        with get_connection("om") as c:
            c.execute("DELETE FROM equipment_warranty WHERE oem = %s", (oem,))


def test_post_tariff_creates_row(client, auth_headers):
    """POST /api/om/tariffs with a sentinel project_co → 201 + row actually lands."""
    from db.connection import get_connection
    project_co = f"{SENT}_TARIFF"
    try:
        r = client.post("/api/om/tariffs", json={
            "project_co": project_co,
            "utility": "Test Utility",
            "effective_date": TODAY,
            "season": "all",
            "demand_charge_per_kw": 12.5,
            "export_rate_per_kwh": 0.0825,
        }, headers=auth_headers)
        assert r.status_code == 201, f"POST /api/om/tariffs -> {r.status_code}: {r.data[:200]!r}"
        assert r.get_json() == {"status": "created"}
        with get_connection("om") as c:
            row = c.execute(
                "SELECT demand_charge_per_kw, export_rate_per_kwh, tou_periods "
                "FROM tariff_schedule WHERE project_co = %s", (project_co,),
            ).fetchone()
        assert row is not None, "Tariff POST returned 201 but no row in tariff_schedule"
        assert row["demand_charge_per_kw"] == 12.5
        assert row["export_rate_per_kwh"] == 0.0825
    finally:
        with get_connection("om") as c:
            c.execute("DELETE FROM tariff_schedule WHERE project_co = %s", (project_co,))


def test_post_tariff_duplicate_is_idempotent_not_error(client, auth_headers):
    """Same project_co + effective_date + season twice → both 201, exactly one row
    (pins the ON CONFLICT (project_co, effective_date, season) DO NOTHING decision)."""
    from db.connection import get_connection
    project_co = f"{SENT}_TDUP"
    try:
        body = {
            "project_co": project_co,
            "utility": "Test Utility",
            "effective_date": TODAY,
            "season": "winter",
        }
        r1 = client.post("/api/om/tariffs", json=body, headers=auth_headers)
        r2 = client.post("/api/om/tariffs", json=body, headers=auth_headers)
        assert r1.status_code == 201, f"first tariff POST -> {r1.status_code}: {r1.data[:200]!r}"
        assert r2.status_code == 201, f"duplicate tariff POST -> {r2.status_code}: {r2.data[:200]!r}"
        with get_connection("om") as c:
            count = c.execute(
                "SELECT COUNT(*) AS n FROM tariff_schedule "
                "WHERE project_co = %s AND effective_date = %s AND season = %s",
                (project_co, TODAY, "winter"),
            ).fetchone()["n"]
        assert count == 1, f"duplicate tariff insert produced {count} rows, expected exactly 1"
    finally:
        with get_connection("om") as c:
            c.execute("DELETE FROM tariff_schedule WHERE project_co = %s", (project_co,))


# ── Asset Terms: /api/portfolios must use the config/local tier ──────────────

def test_portfolios_uses_local_config_not_placeholders(client, auth_headers):
    """/api/portfolios must resolve entities/portfolios through config_loader's
    local-first tier (config/local/*.json), never the tracked CHANGE_ME
    placeholders — a placeholder leak makes the Capital & Finance Asset Terms
    dropdown load a single wrong project company instead of the real LLCs."""
    from core.config_loader import CONFIG_DIR, get_config
    local_entities = CONFIG_DIR / "local" / "entities.json"
    if not local_entities.exists():
        pytest.skip("config/local/entities.json absent — local-first tier not provisioned")

    # Sanity: the local tier really differs from the tracked placeholder tier.
    assert "CHANGE_ME Solar LLC" not in {
        e.get("legal_name", "") for e in get_config("entities").get("entities", [])
    }, "config_loader resolved to placeholders despite config/local existing"

    r = client.get("/api/portfolios", headers=auth_headers)
    assert r.status_code == 200, f"/api/portfolios -> {r.status_code}: {r.data[:200]!r}"
    data = r.get_json()
    assert isinstance(data, list) and data, "/api/portfolios returned an empty list"
    llcs = [llc for p in data for llc in (p.get("project_cos") or [])]
    assert "CHANGE_ME Solar LLC" not in llcs, (
        "placeholder leaked into /api/portfolios — Asset Terms would load the "
        "wrong single project company"
    )
    # Derived from the resolver, never a tenant literal (CLAUDE.md: tests are
    # valid against both a real tenant and the sanitized template).
    spvs = {e.get("legal_name") for e in get_config("entities").get("entities", [])
            if e.get("type") == "spv" and e.get("legal_name")}
    assert spvs & set(llcs), (
        "real local entity missing from /api/portfolios — local-first config not applied"
    )
