"""The investigate tools honour their arguments (they ignored them)."""
from __future__ import annotations

import core.vector_store as vs
from core.om_agent.tools import get_inverter_production, run_tool, search_precedent
from core.om_case.case_file import CaseFile, CaseRecord


def _case(as_of=None):
    c = CaseFile(incident_id=5, as_of=as_of)
    c.telemetry = [CaseRecord({"report_date": f"2026-10-{d:02d}", "cf_pct": float(d)},
                              f"inverter_cf_daily:{d}") for d in range(1, 21)]
    return c


def test_days_limits_the_readings_and_junk_does_not_raise():
    c = _case(as_of="2026-10-20T00:00:00")
    five = get_inverter_production(c, days=5)["readings"]
    assert [r["report_date"] for r in five] == [f"2026-10-{d:02d}" for d in range(15, 21)]
    assert get_inverter_production(c, days="soon")["requested_days"] == 30
    assert get_inverter_production(c, days=9999)["requested_days"] == 90


def test_asking_for_more_days_than_held_says_so():
    out = get_inverter_production(_case(as_of="2026-10-20T00:00:00"), days=90)
    assert out["held_days"] == 30 and "fewer days" in out["note"]


class Store:
    def __init__(self):
        self.args = None

    def hybrid_search(self, query, types, *, k, filters):
        self.args = (query, types, k, filters)
        return [{"content": "self", "metadata": {"incident_id": 5}},
                {"content": "other case", "metadata": {"incident_id": 6}}]


def test_search_precedent_uses_the_query_closed_only_and_excludes_itself(monkeypatch):
    store = Store()
    monkeypatch.setattr(vs, "get_vector_store", lambda: store)
    out = run_tool(_case(), "search_precedent", {"query": "comms board"})
    assert out == {"cases": ["other case"]}
    assert store.args == ("comms board", ["om_case"], 5, {"status": "CLOSED"})


def test_search_precedent_refuses_in_a_replay_and_on_an_empty_query(monkeypatch):
    monkeypatch.setattr(vs, "get_vector_store",
                        lambda: (_ for _ in ()).throw(AssertionError("searched")))
    assert search_precedent(_case(as_of="2026-10-01T00:00:00"), "x")["cases"] == []
    assert search_precedent(_case(), "  ")["cases"] == []
