"""6-vendor-reports.py — WS5 item 7: isolation, honest exit code, UNASSIGNED tickets.

A scan that dies on one odd message dies on the SAME message every day (the
window re-reads it); a classifier outage that prints "opened 0 tickets" and
exits 0 looks identical to a quiet week.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "6-vendor-reports.py"


@pytest.fixture(scope="module")
def vr():
    spec = importlib.util.spec_from_file_location("vendor_reports_scan_edges", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Cur:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class Conn:
    def __init__(self):
        self.writes: list[tuple[str, tuple]] = []
        self.statements: list[str] = []
        self.commits = 0
        self.sites = [{"site_id": 5, "project_co": "Pine Hollow Grange Solar LLC",
                       "short_name": "Pine Hollow"}]
        self.vendor = {"vendor_id": 3, "company_name": "Acme Pest"}

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        low = s.lower()
        self.statements.append(s)
        if low.startswith(("savepoint", "rollback to", "release")):
            return Cur()
        if "from site_registry" in low:
            return Cur(self.sites)
        if "select distinct ae_site_name" in low:
            return Cur()
        if "vendor_site_assignments" in low:
            return Cur([self.vendor])
        if low.startswith("select"):
            return Cur()
        self.writes.append((s, tuple(params)))
        return Cur()

    def commit(self):
        self.commits += 1

    def inserts(self):
        return [w for w in self.writes if w[0].startswith("INSERT INTO incident_tracker")]


class Provider:
    def __init__(self, messages, explode_on=None):
        self.messages = {m.message_id: m for m in messages}
        self.explode_on = explode_on

    def fetch_messages(self, **kw):
        stubs = [SimpleNamespace(message_id=m.message_id, thread_id=m.thread_id, raw={})
                 for m in self.messages.values()]
        return SimpleNamespace(messages=stubs, next_page_token=None)

    def get_message(self, message_id, include_body=False):
        if message_id == self.explode_on:
            raise RuntimeError("graph 429")
        return self.messages[message_id]


def _m(mid, subject, body="There is a large wasp nest by the gate."):
    return SimpleNamespace(message_id=mid, thread_id=f"t-{mid}", subject=subject, body=body,
                           from_="Taylor <conversations@svc-mailer.acmepest.example>",
                           raw={})


GOOD = {"is_site_issue": True, "confidence": 0.9, "work_category": "Vegetation/Pest Control",
        "severity": "medium", "summary": "Wasp nest at gate", "site_hint": "Pine Hollow",
        "reason": "wasp nest"}


@pytest.fixture(autouse=True)
def _env(vr, monkeypatch):
    monkeypatch.setattr(vr, "internal_domain", lambda: "example-tenant.com")


class TestEnvelopeAndConfidence:
    def test_list_envelope_is_unwrapped(self, vr):
        assert vr.normalise_result([GOOD]) == GOOD
        assert vr.normalise_result([[], GOOD]) == GOOD

    @pytest.mark.parametrize("raw", [None, "yes", 3, [], ["x"]])
    def test_anything_else_is_no_verdict(self, vr, raw):
        assert vr.normalise_result(raw) is None

    @pytest.mark.parametrize("value,expected", [
        (0.9, 0.9), ("0.85", 0.85), ("85%", 0.85), ("high", 0.9), ("Medium", 0.6),
        ("unsure", 0.0), (None, 0.0), ([], 0.0), (True, 0.0), (95, 0.95)])
    def test_confidence_never_raises(self, vr, value, expected):
        assert vr.coerce_confidence(value) == pytest.approx(expected)

    def test_scan_survives_a_list_envelope_and_a_word_for_confidence(self, vr, monkeypatch):
        monkeypatch.setattr(vr, "classify", lambda *a: vr.normalise_result(
            [dict(GOOD, confidence="high")]))
        conn = Conn()
        health = vr.RunHealth("t")
        n = vr.scan(conn, Provider([_m("a", "Wasps at Pine Hollow")]), 7, 0.7, False,
                    health=health)
        assert n == 1 and not health.failed
        assert len(conn.inserts()) == 1


class TestIsolationAndExitCode:
    def test_one_failing_message_does_not_stop_the_scan(self, vr, monkeypatch):
        monkeypatch.setattr(vr, "classify", lambda *a: dict(GOOD))
        conn = Conn()
        health = vr.RunHealth("t")
        msgs = [_m("a", "first"), _m("b", "second"), _m("c", "third")]
        n = vr.scan(conn, Provider(msgs, explode_on="b"), 7, 0.7, False, health=health)
        assert n == 2, "a and c are ticketed around the failing b"
        assert health.failed == 1 and health.attempted == 3
        assert any(s.lower().startswith("rollback to savepoint") for s in conn.statements)
        assert vr._exit_code(health) == 0, "one poison message among healthy ones is reported, not fatal"

    def test_classifier_outage_exits_2_instead_of_opened_0(self, vr, monkeypatch):
        monkeypatch.setattr(vr, "classify", lambda *a: None)
        conn = Conn()
        health = vr.RunHealth("t")
        n = vr.scan(conn, Provider([_m("a", "x"), _m("b", "y")]), 7, 0.7, False, health=health)
        assert n == 0 and health.all_failed
        assert vr._exit_code(health) == 2
        # and nothing was recorded as a verdict: both retry tomorrow
        assert not [w for w in conn.writes if "om_scan_log" in w[0]]

    def test_an_empty_window_is_not_a_failure(self, vr):
        health = vr.RunHealth("t")
        vr.scan(Conn(), Provider([]), 7, 0.7, False, health=health)
        assert vr._exit_code(health) == 0

    def test_no_commit_happens_inside_the_savepoint(self, vr):
        """A COMMIT destroys the savepoint; _record used to commit."""
        import inspect
        assert "conn.commit()" not in inspect.getsource(vr._record)
        assert "conn.commit()" not in inspect.getsource(vr._scan_message)


class TestUnlocatedReport:
    def test_confident_report_with_no_site_opens_an_unassigned_ticket(self, vr, monkeypatch):
        monkeypatch.setattr(vr, "classify", lambda *a: dict(GOOD, site_hint="Mars Colony"))
        conn = Conn()
        n = vr.scan(conn, Provider([_m("a", "Wasps somewhere")]), 7, 0.7, False,
                    health=vr.RunHealth("t"))
        assert n == 1
        sql, params = conn.inserts()[0]
        site_name, site_id = params[0], params[1]
        assert site_id is None
        assert site_name == "Mars Colony", "the reporter's own words, for the human placing it"
        assert "UNASSIGNED" in params[-1]
        assert "'vendor_email'" in sql

    def test_low_confidence_unlocated_report_is_still_skipped(self, vr, monkeypatch):
        monkeypatch.setattr(vr, "classify",
                            lambda *a: dict(GOOD, site_hint="Mars", confidence=0.3))
        conn = Conn()
        n = vr.scan(conn, Provider([_m("a", "x")]), 7, 0.7, False, health=vr.RunHealth("t"))
        assert n == 0 and not conn.inserts()
