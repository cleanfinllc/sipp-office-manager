"""A covenant's measurement_freq must reach the verdict and the dashboard.

OPEN_WORK.md item 5: `measurement_freq` was SELECTed in both arms of the
covenant UNION and then never used. The monitor runs monthly, and every covenant
extracted from the executed documents is tested ANNUALLY — so a monthly reading
below an annual threshold is INDICATIVE, never itself a breach to escalate to a
lender. The engine now carries `measurement_freq` and `indicative` in the
verdict, and the monitor persists both columns.
"""
from __future__ import annotations

from pathlib import Path

from core.finance.dscr import compute_monthly_dscr_for_llc

ROOT = Path(__file__).resolve().parents[2]


def _result(covenants):
    return compute_monthly_dscr_for_llc(
        "Example Solar LLC", 2026, 3, cfads=80_000, debt_service=100_000,
        lease_rent=0, covenants=covenants,
    )


def test_annual_covenant_below_threshold_is_indicative():
    """A monthly reading on an annually-tested covenant is a warning, not a
    breach — the number must not reach a lender as a covenant failure."""
    r = _result([
        {"metric": "dscr", "threshold": 1.25, "operator": ">=",
         "measurement_freq": "annual"},
    ])
    assert r["breach"] is True
    assert r["indicative"] is True
    assert r["measurement_freq"] == "annual"


def test_monthly_covenant_below_threshold_is_a_real_breach():
    """A monthly-tested covenant read monthly is assessed monthly — the gap is
    genuinely a breach, not indicative."""
    r = _result([
        {"metric": "dscr", "threshold": 1.25, "operator": ">=",
         "measurement_freq": "monthly"},
    ])
    assert r["breach"] is True
    assert r["indicative"] is False
    assert r["measurement_freq"] == "monthly"


def test_covenant_without_freq_defaults_to_quarterly_indicative():
    """The schema default is 'quarterly'. A quarterly covenant read monthly is
    indicative too — only a true monthly test has a binding monthly verdict."""
    r = _result([
        {"metric": "dscr", "threshold": 1.25, "operator": ">="},
    ])
    assert r["breach"] is True
    assert r["measurement_freq"] == "quarterly"
    assert r["indicative"] is True


def test_no_covenant_has_no_freq_and_is_not_indicative():
    r = _result([])
    assert r["has_covenant"] is False
    assert r["measurement_freq"] is None
    assert r["indicative"] is False


def test_passing_monthly_reading_on_annual_covenant_is_also_indicative():
    """Q4 (WS11): a monthly row is a "monthly indicator" for a covenant tested
    annually, pass and fail alike. One strong month is not compliance with an
    annual test; the binding verdict comes from the trailing window."""
    r = compute_monthly_dscr_for_llc(
        "Example Solar LLC", 2026, 3, cfads=150_000, debt_service=100_000,
        lease_rent=0,
        covenants=[{"metric": "dscr", "threshold": 1.25, "operator": ">=",
                    "measurement_freq": "annual"}],
    )
    assert r["breach"] is False
    assert r["indicative"] is True
    assert r["measurement_freq"] == "annual"


def test_passing_monthly_reading_on_monthly_covenant_is_binding():
    r = compute_monthly_dscr_for_llc(
        "Example Solar LLC", 2026, 3, cfads=150_000, debt_service=100_000,
        lease_rent=0,
        covenants=[{"metric": "dscr", "threshold": 1.25, "operator": ">=",
                    "measurement_freq": "monthly"}],
    )
    assert r["breach"] is False and r["indicative"] is False


def test_monitor_reads_freq_and_persists_it():
    """The monitor must carry measurement_freq through the covenant UNION and
    write measurement_freq + indicative to dscr_results — otherwise the schema
    columns stay empty and the dashboard can't reflect the distinction."""
    src = (ROOT / "modules" / "dscr-monitor" / "scripts"
           / "run_dscr_monitor.py").read_text()
    assert "c.measurement_freq" in src, (
        "the covenant UNION must SELECT measurement_freq"
    )
    assert '"measurement_freq": row["measurement_freq"]' in src, (
        "the covenant dict passed to the engine must carry measurement_freq"
    )
    assert "measurement_freq" in src and "indicative" in src
    assert "INSERT INTO dscr_results" in src
    assert "measurement_freq=EXCLUDED.measurement_freq" in src
    assert "indicative=EXCLUDED.indicative" in src


def test_schema_has_freq_and_indicative_columns():
    src = (ROOT / "db" / "schema_postgres.sql").read_text()
    assert "measurement_freq  TEXT" in src, (
        "dscr_results needs a measurement_freq TEXT column"
    )
    assert "indicative        BOOLEAN" in src, (
        "dscr_results needs an indicative BOOLEAN column"
    )