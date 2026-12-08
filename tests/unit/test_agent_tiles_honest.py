"""A green agent tile means the agent did its job — not merely that it exited 0.

Two tiles were green while producing nothing (2026-11-13 GUI sweep):

* om_weekly — its QuickBooks step had found no new cost since 2025-02 and
  exited 0 every week, so the P&L carried no PM / insurance / accounting cost;
* rec_tracker — "no incentive entries configured — nothing to do", recorded as
  a success for months.

A stopped input is DEGRADED (exit 2, amber); "nothing configured" is its own
status, ``not_configured`` (grey), never a success.
"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

from core.run_health import NOT_CONFIGURED_MARKER, NOT_CONFIGURED_STATUS, not_configured_reason

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 11, 13)
CFG = {"paths": {"vendor_type_map": {"heliodyne": "Preventative Maintenance",
                                     "shield insurance": "Insurance"}}}


def _fq():
    path = ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py"
    spec = importlib.util.spec_from_file_location("fetch_qbo_costs_tiles", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rec(cost_type, txn_date):
    return {"cost_type": cost_type, "txn_date": txn_date, "amount": 1.0}


def test_costs_that_stopped_arriving_degrade_the_run():
    """Production shape: the newest PM payment QBO returns is Feb 2025."""
    fq = _fq()
    msgs = fq.stale_cost_types(
        [_rec("Preventative Maintenance", "2025-02-13"), _rec("Insurance", "2026-10-20")],
        ["Preventative Maintenance", "Insurance"], CFG, TODAY)
    assert len(msgs) == 1 and "Preventative Maintenance" in msgs[0]
    assert "2025-02-13" in msgs[0] and "638 days ago" in msgs[0]


def test_a_mapped_cost_type_with_no_payments_at_all_degrades():
    msgs = _fq().stale_cost_types([], ["Insurance"], CFG, TODAY)
    assert msgs and "no Insurance payments at all" in msgs[0]


def test_recent_costs_and_unmapped_types_are_quiet():
    fq = _fq()
    assert fq.stale_cost_types([_rec("Insurance", "2026-09-01")], ["Insurance"], CFG, TODAY) == []
    # nobody is mapped to Accounting in this tenant: nothing is expected of it
    assert fq.stale_cost_types([], ["Accounting / Admin"], CFG, TODAY) == []
    assert fq.stale_cost_types([_rec("Insurance", "not-a-date")], ["Insurance"], CFG, TODAY) == []


def test_the_gap_is_tenant_configurable_and_the_check_feeds_run_health():
    fq = _fq()
    recs = [_rec("Insurance", "2026-07-01")]                      # 135 days
    assert fq.stale_cost_types(recs, ["Insurance"], CFG, TODAY, 90)
    assert fq.stale_cost_types(recs, ["Insurance"], CFG, TODAY, 180) == []
    src = (ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py").read_text()
    call = src.split("for msg in stale_cost_types(", 1)[1][:200]
    assert "health.degraded(msg)" in call, "a stale input must reach the exit code"
    assert 'get("qbo_max_gap_days", QBO_MAX_GAP_DAYS)' in src


# ── not configured ───────────────────────────────────────────────────────────

def test_the_marker_is_read_only_on_a_clean_exit():
    out = f"working\n{NOT_CONFIGURED_MARKER} no incentive entries\ndone"
    assert not_configured_reason(out, 0) == "no incentive entries"
    assert not_configured_reason(out, 2) is None
    assert not_configured_reason("all fine", 0) is None
    assert not_configured_reason(f"x {NOT_CONFIGURED_MARKER} mid-line", 0) is None


class _History:
    def __init__(self): self.saved = []
    def update_review(self, run_id, review): self.saved.append((run_id, review))


class _LLM:
    calls = 0
    def is_available(self): return True
    def review_output(self, text):
        _LLM.calls += 1
        return {"approved": True, "status": "success"}


def _review(stdout, rc=0):
    from core.supervisor import Supervisor
    _LLM.calls = 0
    history = _History()
    review = Supervisor(_LLM(), history).review(
        run_id=1, agent_key="rec_tracker", agent_name="REC", stdout=stdout, stderr="",
        returncode=rc, duration_seconds=1.0)
    return review, _LLM.calls, history.saved


def test_an_unconfigured_agent_is_recorded_as_not_configured_never_success():
    review, calls, saved = _review(f"{NOT_CONFIGURED_MARKER} no incentive entries in incentives.json")
    assert review["status"] == NOT_CONFIGURED_STATUS != "success"
    assert "no incentive entries" in review["headline"]
    assert calls == 0 and saved and saved[0][1]["status"] == NOT_CONFIGURED_STATUS


def test_a_crash_or_a_logged_error_is_never_excused_as_not_configured():
    marker = f"{NOT_CONFIGURED_MARKER} nothing"
    assert _review(marker, rc=1)[0]["status"] != NOT_CONFIGURED_STATUS
    noisy = marker + "\nTraceback (most recent call last):\n  File x\nKeyError: 'boom'"
    assert _review(noisy)[0]["status"] != NOT_CONFIGURED_STATUS


def test_rec_tracker_says_so_and_the_tile_is_grey():
    src = (ROOT / "modules" / "rec-tracker" / "scripts" / "run_rec_tracker.py").read_text()
    assert f'print("{NOT_CONFIGURED_MARKER} ' in src
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    assert "s === 'not_configured') counts.unconfigured++" in html
    assert "not configured</span>" in html
    # the tile colour falls through to the grey class for any non-run status
    assert ": s === 'running' ? 'am-running' : 'am-never';" in html
