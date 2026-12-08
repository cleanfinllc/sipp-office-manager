"""Pins the single-writer ingest path for per-inverter daily CF history.

The root failure this protects: two inline UPDATEs (brief path and API path,
the latter a verbatim copy of the matcher) overwrote `inverter_registry.last_cf_*`
every run, so per-inverter history never existed. `ingest_inverter_day()` is the
only function that may write the `inverter_cf_daily` history table or the
`last_cf_*` cache. These tests assert the *contract* with a fake connection
(the emitted SQL and parameter tuples), because the unit suite runs without a
Postgres connection.

Pinned behavior:
  - History accumulates by date (one row per inverter per day, never dropped)
  - Re-running a date upserts in place (ON CONFLICT on inverter_id, report_date)
  - An unknown (cf_pct None) is persisted with NULL status — never 0.0, never
    'non-working', never a fault
  - The registry cache guard never lets an older date regress a newer one
  - A name that matches nothing is counted loudly and never aborts the run
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_SCRIPT = (
    REPO_ROOT / "modules" / "om-manager" / "scripts" / "1-parse-alsoEnergy.py"
)


def _load_module():
    """Import 1-parse-alsoEnergy.py (dash-prefixed name, so importlib)."""
    if sys.modules.get("parse_alsoenergy"):
        return sys.modules["parse_alsoenergy"]
    sys.path.insert(0, str(REPO_ROOT))
    spec = importlib.util.spec_from_file_location(
        "parse_alsoenergy", _SCRIPT
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules["parse_alsoenergy"] = mod
    return mod


class _FakeRow:
    """A single row with dict-style access, matching the conn contract."""

    def __init__(self, **kwargs):
        self._data = kwargs

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def keys(self):
        return self._data.keys()


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows
        self._pos = 0

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Records every execute for later assertion.

    inverter_registry rows are served from `registry` here so the matcher has
    something to find (registry id 89 = the Harborview SMA row shape).
    """

    def __init__(self, registry=None):
        self.executions: list[tuple[str, tuple]] = []
        self.registry = registry or [
            _FakeRow(inverter_id=89, ae_inverter_name="SMA CORE-1 62kW - Inv 1",
                     ae_site_name="Crestline Harborview", rated_kw=62.0),
        ]

    def execute(self, sql, params=None):
        params = tuple(params or ())
        self.executions.append((sql, params))
        lower = sql.lower().lstrip()
        if lower.startswith("select") and "inverter_registry" in lower:
            return _FakeResult(self.registry)
        return _FakeResult([])


def _history_inserts(conn):
    return [e for e in conn.executions if "INSERT INTO inverter_cf_daily" in e[0]]


def _cache_updates(conn):
    return [e for e in conn.executions
            if "UPDATE inverter_registry" in e[0]]


def test_history_accumulates_by_date():
    """Two dates -> two history rows for the same inverter, never overwritten."""
    mod = _load_module()
    conn = _FakeConn()
    reading = {
        "ae_site_name": "Crestline Harborview",
        "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
        "cf_pct": 81.0,
        "status": "normal",
        "site_avg_cf_pct": 60.0,
        "energy_kwh": 1206.9,
        "hours_reported": 24,
    }
    mod.ingest_inverter_day(conn, "2026-08-06", [reading], source="api")
    mod.ingest_inverter_day(conn, "2026-08-07", [reading], source="api")

    inserts = _history_inserts(conn)
    assert len(inserts) == 2, "each date must produce its own history row"
    dates = {params[1] for _, params in inserts}
    assert dates == {"2026-08-06", "2026-08-07"}


def test_upsert_is_idempotent_on_conflict():
    """Re-running the same date must UPDATE in place, never duplicate."""
    mod = _load_module()
    conn = _FakeConn()
    reading = {
        "ae_site_name": "Crestline Harborview",
        "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
        "cf_pct": 81.0,
        "status": "normal",
        "site_avg_cf_pct": 60.0,
    }
    mod.ingest_inverter_day(conn, "2026-08-07", [reading], source="brief")
    mod.ingest_inverter_day(conn, "2026-08-07", [reading], source="api")

    inserts = _history_inserts(conn)
    assert len(inserts) == 2
    for sql, _ in inserts:
        # A re-run must upsert on the natural key, never grow a second row.
        assert "ON CONFLICT (inverter_id, report_date) DO UPDATE" in sql


def test_unknown_stays_unknown_never_zero():
    """cf_pct None is persisted with NULL status — not 0.0, not non-working."""
    mod = _load_module()
    conn = _FakeConn()
    reading = {
        "ae_site_name": "Crestline Harborview",
        "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
        "cf_pct": None,
        "status": None,
        "site_avg_cf_pct": None,
    }
    res = mod.ingest_inverter_day(conn, "2026-08-07", [reading], source="brief")

    assert res["unknown"] == 1
    inserts = _history_inserts(conn)
    assert len(inserts) == 1
    _, params = inserts[0]
    # params: inverter_id, report_date, cf_pct, energy_kwh, hours_reported,
    #         rated_kw, status, site_avg_cf_pct, source, site, inv_name
    assert params[2] is None, "unknown must store NULL cf, never 0.0"
    assert params[6] is None, "unknown must store NULL status"
    assert params[8] == "brief"

    cache = _cache_updates(conn)
    assert len(cache) == 1
    assert cache[0][1][1] is None, "cache status must be NULL for unknown"


def test_cache_guard_never_regresses_newer_date():
    """The registry cache may only move forward in time (backfill-safe)."""
    mod = _load_module()
    conn = _FakeConn()
    reading = {
        "ae_site_name": "Crestline Harborview",
        "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
        "cf_pct": 9.7,
        "status": "underperforming",
        "site_avg_cf_pct": 55.0,
    }
    mod.ingest_inverter_day(conn, "2026-07-01", [reading], source="backfill_bindata")

    cache = _cache_updates(conn)
    assert len(cache) == 1
    sql, _ = cache[0]
    assert "last_cf_date IS NULL OR ?::date >= last_cf_date::date" in sql


def test_no_match_is_loud_and_does_not_abort():
    """An unmatched inverter name is counted, skipped, and never blocks later rows."""
    mod = _load_module()
    conn = _FakeConn(registry=[
        _FakeRow(inverter_id=89, ae_inverter_name="SMA CORE-1 62kW - Inv 1",
                 ae_site_name="Crestline Harborview", rated_kw=62.0),
    ])
    rows = [
        {"ae_site_name": "Crestline Harborview",
         "ae_inverter_name": "SMA CORE-1 62kW - Inv 1 capacity (DC)",
         "cf_pct": 18.9, "status": "underperforming", "site_avg_cf_pct": 22.29},
        {"ae_site_name": "Crestline Harborview",
         "ae_inverter_name": "CHIMERA - Not a Real Inverter",
         "cf_pct": 55.0, "status": "normal", "site_avg_cf_pct": 40.0},
        {"ae_site_name": "Crestline Harborview",
         "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
         "cf_pct": 81.0, "status": "normal", "site_avg_cf_pct": 60.0},
    ]
    res = mod.ingest_inverter_day(conn, "2026-08-07", rows, source="api")

    assert res["no_match"] == 1
    assert res["updated"] == 2, "the later valid rows must still be written"
    inserts = _history_inserts(conn)
    assert len(inserts) == 2


def test_rated_kw_falls_back_to_registry():
    """Without a feed-supplied divisor, rated_kw comes from the registry row."""
    mod = _load_module()
    conn = _FakeConn()
    reading = {
        "ae_site_name": "Crestline Harborview",
        "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
        "cf_pct": 81.0,
        "status": "normal",
        "site_avg_cf_pct": 60.0,
    }
    mod.ingest_inverter_day(conn, "2026-08-07", [reading], source="api")

    _, params = _history_inserts(conn)[0]
    # params[5] is rated_kw
    assert params[5] == 62.0


def test_rated_kw_prefers_feed_supplied_divisor():
    """A feed-supplied rated_kw (the divisor cf_pct was actually computed
    against — ae_lib's extracted ratedKw, which can differ from the registry
    nameplate) must win over the registry value, or the stored row cannot be
    reconstructed from its own columns."""
    mod = _load_module()
    conn = _FakeConn()
    reading = {
        "ae_site_name": "Crestline Harborview",
        "ae_inverter_name": "SMA CORE-1 62kW - Inv 1",
        "cf_pct": 42.38,
        "status": "normal",
        "site_avg_cf_pct": 40.01,
        "rated_kw": 118.75,
        "energy_kwh": 1150.25,
        "hours_reported": 24,
    }
    mod.ingest_inverter_day(conn, "2026-08-07", [reading], source="api")

    _, params = _history_inserts(conn)[0]
    assert params[5] == 118.75, "feed divisor must be stored, not the nameplate"
    assert params[3] == 1150.25
    assert params[4] == 24