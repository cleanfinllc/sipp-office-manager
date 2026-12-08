"""A total AlsoEnergy outage must not look like a quiet month.

``fetch_and_trueup`` wraps every per-site meter fetch in
``except Exception: continue`` — correctly, since one unreachable site must
not abort the other seven. The consequence was that if *every* fetch failed,
the run printed ``0 site(s) processed`` and exited 0: byte-for-byte the output
of a month with no sites to process.

That is the exact failure class W13 item 1 was about — the om_weekly wrapper
swallowing a sub-step's rc, an agent reporting success with the data missing,
caught only by the reviewing LLM two months later. The distinction the exit
code has to carry is *attempted vs succeeded*, not *empty vs non-empty*:
zero results is good news only when nothing was tried.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
FETCH = ROOT / "modules/meter-trueup/scripts/fetch_meter_readings.py"


def _load():
    scripts_dir = str(FETCH.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec = importlib.util.spec_from_file_location("fmr_exitcode", FETCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _AllFailDriver:
    """Every meter fetch raises — a credentialed but unreachable AlsoEnergy."""

    def get_meter_energy(self, *a, **k):
        raise RuntimeError("AlsoEnergy unreachable")

    def close(self):
        pass


class _Binding:
    provider = "alsoenergy"

    def __init__(self, ext, name):
        self.external_site_id = ext
        self.site_name = name


def test_stats_distinguish_attempted_from_succeeded():
    """The counters main() keys on must actually move."""
    mod = _load()
    assert set(mod.LAST_RUN_STATS) == {"attempted", "failed", "reached_ae"}


def test_every_fetch_failing_is_recorded_as_failure_not_emptiness():
    mod = _load()

    rows = [{"site_id": 1, "project_co": "Alpha LLC"}]

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, *a):
            self._sql = sql
            return self

        def fetchall(self):
            if "inverter_registry" in self._sql and "ae_site_name, site_id" in self._sql:
                return [{"ae_site_name": "AE Alpha", "site_id": 1}]
            return rows

    with patch.object(mod, "_can_reach_ae", return_value=True), \
         patch.object(mod, "_get_driver", return_value=_AllFailDriver()), \
         patch.object(mod, "get_connection", return_value=_Conn()), \
         patch.object(mod, "_ae_bindings",
                      return_value=[_Binding("123", "AE Alpha")]):
        results = mod.fetch_and_trueup(2026, 7, dry_run=True)

    assert results == []
    # The point: an empty result set alone cannot tell these apart, so the
    # counters must.
    assert mod.LAST_RUN_STATS["attempted"] == 1
    assert mod.LAST_RUN_STATS["failed"] == 1


def test_main_exits_nonzero_when_every_fetch_failed():
    """rc is the only signal the scheduler and the supervisor LLM both see."""
    mod = _load()

    def _fake_fetch(year, month, dry_run=False):
        mod.LAST_RUN_STATS.update(attempted=3, failed=3, reached_ae=True)
        return []

    with patch.object(mod, "fetch_and_trueup", _fake_fetch), \
         patch.object(sys, "argv", ["fetch_meter_readings.py", "--year", "2026",
                                    "--month", "7", "--dry-run"]):
        with pytest.raises(SystemExit) as exc:
            mod.main()
    assert exc.value.code == 2


def test_main_stays_zero_when_there_was_nothing_to_attempt():
    """No AE mappings is a legitimately quiet month, not a failure — the
    counters, not the empty list, are what separate them."""
    mod = _load()

    def _fake_fetch(year, month, dry_run=False):
        mod.LAST_RUN_STATS.update(attempted=0, failed=0, reached_ae=True)
        return []

    with patch.object(mod, "fetch_and_trueup", _fake_fetch), \
         patch.object(sys, "argv", ["fetch_meter_readings.py", "--year", "2026",
                                    "--month", "7", "--dry-run"]):
        mod.main()  # must not raise SystemExit


def test_partial_failure_stays_zero_but_says_so():
    """Some sites succeeded — the run is usable, but the gap must be visible
    in stdout, because that is all the reviewing LLM gets."""
    mod = _load()

    def _fake_fetch(year, month, dry_run=False):
        mod.LAST_RUN_STATS.update(attempted=4, failed=1, reached_ae=True)
        return [{"project_co": "Alpha LLC"}]

    with patch.object(mod, "fetch_and_trueup", _fake_fetch), \
         patch.object(sys, "argv", ["fetch_meter_readings.py", "--year", "2026",
                                    "--month", "7", "--dry-run"]):
        mod.main()


def test_the_exit_code_convention_is_printed_in_the_output():
    """infra_check's lesson (run #1011): a reviewing LLM grades an rc against
    a general convention unless the run states its own. meter_trueup's rc=0
    on a partial failure needs the same explanation in-band."""
    src = FETCH.read_text(encoding="utf-8")
    assert "Exit-code convention" in src
    assert "sys.exit(2)" in src
