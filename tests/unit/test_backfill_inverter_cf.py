"""Pins the incident-CF snapshot parser used by backfill-inverter-cf.py.

The 105 incident_tracker snapshots are the only surviving per-inverter CF
history before the live-window backfill. These tests pin that an unparseable
or non-CF fault detail is never mis-extracted.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = REPO_ROOT / "modules" / "om-manager" / "scripts" / "backfill-inverter-cf.py"


def _load():
    if sys.modules.get("backfill_inverter_cf"):
        return sys.modules["backfill_inverter_cf"]
    spec = importlib.util.spec_from_file_location("backfill_inverter_cf", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO_ROOT))
    spec.loader.exec_module(mod)
    sys.modules["backfill_inverter_cf"] = mod
    return mod


_mod = _load()


class _Row:
    def __init__(self, **kw):
        self._d = kw

    def __getitem__(self, k):
        return self._d.get(k)


def test_cf_regex_parses():
    assert _mod.CF_RE.search("CF=18.9%").group(1) == "18.9"
    assert _mod.CF_RE.search("Underperforming CF=31.6%").group(1) == "31.6"
    assert _mod.CF_RE.search("Non-Working CF~0") is None, "0.0 has no = sign"


def test_incident_backfill_execute_sets_provenance_and_source():
    rows = [
        _Row(incident_id=314, ae_site_name="Crestline Harborview",
             ae_inverter_name="SMA CORE-1 62kW - Inv 1", inverter_id=89,
             fault_details="CF=18.9%",
             detected_at="2026-08-06 00:00:00+00"),
    ]
    executed = []

    class Conn:
        def execute(self, sql, params=None):
            executed.append((sql, tuple(params or ())))
            if "FROM incident_tracker" in sql:
                return SimpleNamespace(fetchall=lambda: rows)
            if "RETURNING id" in sql:
                return SimpleNamespace(fetchone=lambda: SimpleNamespace(id=1))
            return SimpleNamespace(fetchone=lambda: None)

    _mod._incident_backfill(Conn(), execute=True)
    ins = [(s, p) for s, p in executed if "INSERT INTO inverter_cf_daily" in s]
    assert len(ins) == 1
    sql, params = ins[0]
    assert "backfill_incident" in sql
    # params: inv_id, report_date, cf, site, inv_name
    assert params[0] == 89
    assert params[2] == 18.9
    assert params[3] == "Crestline Harborview"
    assert params[4] == "SMA CORE-1 62kW - Inv 1"


def test_incident_backfill_dry_run_writes_nothing():
    rows = [
        _Row(incident_id=314, ae_site_name="Crestline Harborview",
             ae_inverter_name="SMA CORE-1 62kW - Inv 1", inverter_id=89,
             fault_details="CF=18.9%",
             detected_at="2026-08-06 00:00:00+00"),
    ]
    executed = []

    class Conn:
        def execute(self, sql, params=None):
            executed.append((sql, tuple(params or ())))
            if "FROM incident_tracker" in sql:
                return SimpleNamespace(fetchall=lambda: rows)
            return SimpleNamespace(fetchone=lambda: None)

    _mod._incident_backfill(Conn(), execute=False)
    assert not any("INSERT INTO inverter_cf_daily" in s for s, _ in executed)