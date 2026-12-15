"""entity_calendar: a deadline is 'reminded' only when an email actually left.

Pins WS7 items 1-2. Fixtures use the real InCorp calendarItems shape
(see CLAUDE.md, "Entity Calendar — API, Not a Browser").
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "entity-calendar" / "scripts"


@pytest.fixture(scope="module")
def sc():
    sys.path.insert(0, str(SCRIPTS))
    return load_script(SCRIPTS / "scrape-incorp.py", "_scrape_incorp_t")


@pytest.fixture(scope="module")
def api():
    sys.path.insert(0, str(SCRIPTS))
    return load_script(SCRIPTS / "incorp_api.py", "_incorp_api_t")


def _raw(item_id, due, subject="Annual Report Due", completed=None):
    return {"id": item_id, "dueDate": f"{due}T00:00:00", "subject": subject,
            "entityName": "Entity 1, LLC (1) [CA-DLLC]", "itemTypeId": 1,
            "dateTimeCompleted": completed}


class _Cur:
    def __init__(self, rows=None, rowcount=0):
        self._rows, self.rowcount = rows or [], rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, upcoming=(), existing=False):
        self.upcoming = list(upcoming)
        self.existing = existing
        self.sql: list[tuple[str, tuple]] = []
        self.commits = 0

    def execute(self, sql, params=()):
        self.sql.append((" ".join(sql.split()), params))
        if "FROM entity_calendar_events" in sql and "reminded_at IS NULL" in sql:
            return _Cur(self.upcoming)
        if sql.lstrip().startswith("SELECT id FROM entity_calendar_events"):
            return _Cur([{"id": 1}] if self.existing else [])
        return _Cur()

    def commit(self):
        self.commits += 1

    def close(self):
        pass

    def marked(self):
        return [p for s, p in self.sql if "SET reminded_at = NOW()" in s]


def _run(sc, monkeypatch, conn, events, sent):
    monkeypatch.setattr(sc, "load_credentials", lambda: {"username": "u", "password": "p"})
    monkeypatch.setattr(sc, "fetch_calendar", lambda creds, debug=False: events)
    monkeypatch.setattr(sc, "get_connection", lambda name: conn)
    monkeypatch.setattr(sc, "send_reminder", lambda ev, no_email: sent)
    return sc.main([])


def _upcoming():
    return [{"id": 7, "event_id": "incorp:7",
             "event_date": (date.today() + timedelta(days=3)).isoformat(),
             "event_title": "Annual Report Due", "entity_name": "E", "event_type": "x",
             "state": "CA", "notes": "", "overdue": False}]


def test_unsent_reminder_is_not_marked_and_exits_2(sc, monkeypatch, capsys):
    conn = FakeConn(upcoming=_upcoming())
    rc = _run(sc, monkeypatch, conn, sc._parse_calendar_items([_raw(7, "2030-01-01")]), sent=False)
    assert conn.marked() == []
    assert rc == 2
    out = capsys.readouterr().out
    assert "SIDE EFFECT FAILED" in out and "Exit codes: 0 = inputs complete" in out


def test_sent_reminder_is_marked_and_exits_0(sc, monkeypatch):
    conn = FakeConn(upcoming=_upcoming())
    rc = _run(sc, monkeypatch, conn, sc._parse_calendar_items([_raw(7, "2030-01-01")]), sent=True)
    assert conn.marked() == [(7,)]
    assert rc == 0


def test_mail_auth_failure_makes_send_reminder_return_false(sc, monkeypatch):
    import core.providers.mail as mail

    def boom(purpose=None):
        raise RuntimeError("gmail_auth=service_account but no key")

    monkeypatch.setattr(mail, "get_mail_provider", boom)
    monkeypatch.setattr(sc, "load_company_profile",
                        lambda: {"admin_email": "a@example.com", "notification_email": "a@example.com"})
    assert sc.send_reminder(_upcoming(), no_email=False) is False


def test_send_failure_returns_false_not_raise(sc, monkeypatch):
    import core.providers.mail as mail

    class P:
        def send_message(self, **kw):
            raise RuntimeError("429")

    monkeypatch.setattr(mail, "get_mail_provider", lambda purpose=None: P())
    monkeypatch.setattr(sc, "load_company_profile",
                        lambda: {"admin_email": "a@example.com", "notification_email": "a@example.com"})
    assert sc.send_reminder(_upcoming(), no_email=False) is False


def test_missing_address_returns_false(sc, monkeypatch):
    monkeypatch.setattr(sc, "load_company_profile", lambda: {})
    assert sc.send_reminder(_upcoming(), no_email=False) is False


def test_empty_fetch_still_runs_reminder_query(sc, monkeypatch):
    """An overdue filing already in the table must alert on a day the fetch is empty."""
    overdue = _upcoming()
    overdue[0]["overdue"] = True
    conn = FakeConn(upcoming=overdue)
    seen = []
    monkeypatch.setattr(sc, "load_credentials", lambda: {"password": "p"})
    monkeypatch.setattr(sc, "fetch_calendar", lambda creds, debug=False: [])
    monkeypatch.setattr(sc, "get_connection", lambda name: conn)
    monkeypatch.setattr(sc, "send_reminder", lambda ev, no_email: seen.append(ev) or True)
    rc = sc.main([])
    assert seen and seen[0][0]["overdue"] is True
    assert rc == 2  # an empty answer is degraded
    # and an empty fetch must never supersede the whole calendar
    assert not any("superseded" in s for s, _ in conn.sql)


def test_event_id_follows_item_id_so_a_moved_date_keeps_its_row(sc):
    a = sc._parse_calendar_items([_raw(42, "2026-12-01")])[0]
    b = sc._parse_calendar_items([_raw(42, "2027-01-15")])[0]
    assert sc.make_event_id(a) == sc.make_event_id(b) == "incorp:42"


def test_moved_date_resets_reminded_at(sc):
    conn = FakeConn(existing=True)
    sc.upsert_events(conn, sc._parse_calendar_items([_raw(42, "2027-01-15")]))
    upd = [s for s, _ in conn.sql if s.startswith("UPDATE")][0]
    assert "reminded_at = CASE WHEN event_date IS DISTINCT FROM" in upd
    assert "status='active'" in upd


def test_supersede_marks_absent_open_rows_never_deletes(sc):
    conn = FakeConn()
    evs = sc._parse_calendar_items([_raw(1, "2027-01-01"), _raw(2, "2027-02-01")])
    sc.supersede_absent(conn, evs)
    sql, params = conn.sql[-1]
    assert sql.startswith("UPDATE entity_calendar_events SET status = 'superseded'")
    assert "DELETE" not in sql
    assert "completed_at IS NULL" in sql
    assert params == ("incorp:1", "incorp:2")


def test_supersede_with_no_events_is_a_noop(sc):
    conn = FakeConn()
    assert sc.supersede_absent(conn, []) == 0
    assert conn.sql == []


def test_reminder_query_excludes_superseded(sc):
    conn = FakeConn()
    sc.get_upcoming_events(conn)
    assert "status = 'active'" in conn.sql[-1][0]


def test_missing_total_is_an_error_not_an_empty_calendar(api, monkeypatch):
    client = api.IncorpClient()
    monkeypatch.setattr(client, "_calendar_page", lambda **kw: {"calendarItems": []})
    with pytest.raises(api.IncorpError, match="total"):
        client.calendar_items()


def test_explicit_zero_total_is_a_valid_empty_calendar(api, monkeypatch):
    client = api.IncorpClient()
    monkeypatch.setattr(client, "_calendar_page", lambda **kw: {"total": 0, "calendarItems": []})
    assert client.calendar_items() == []
