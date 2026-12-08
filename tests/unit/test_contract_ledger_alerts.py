"""contract_ledger: a passed key date keeps alerting until completed, and the
alert is actually delivered.  WS7 item 7."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from core.run_health import RunHealth
from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "contract-ledger" / "scripts" / "run_contract_ledger.py"
TODAY = date(2026, 11, 10)


@pytest.fixture()
def cl():
    return load_script(SCRIPT, "_run_contract_ledger_t")


def _contract(key_dates, cid=1):
    return {"contract_id": cid, "counterparty": "Counterparty A", "contract_type": "lease",
            "project_co": "Entity1 LLC", "key_dates": key_dates}


def test_past_due_item_still_alerts_the_day_after(cl):
    kd = json.dumps([{"label": "Renewal notice", "date": "2026-11-09", "reminder_days": 30}])
    (a,) = cl.collect_alerts([_contract(kd)], TODAY)
    assert a["overdue"] is True and a["days_until"] == -1


def test_completed_marker_silences_it(cl):
    kd = [{"label": "Renewal notice", "date": "2026-11-09", "completed": True},
          {"label": "Option", "date": "2026-10-01", "completed_at": "2026-10-02"}]
    assert cl.collect_alerts([_contract(kd)], TODAY) == []


def test_future_item_outside_window_is_ignored_inside_is_kept(cl):
    kd = [{"label": "far", "date": "2027-06-01", "reminder_days": 30},
          {"label": "near", "date": "2026-11-20", "reminder_days": 30}]
    labels = [a["label"] for a in cl.collect_alerts([_contract(kd)], TODAY)]
    assert labels == ["near"]


def test_unreadable_date_degrades_but_does_not_kill_the_run(cl):
    kd = [{"label": "bad", "date": "next spring"}, {"label": "ok", "date": "2026-11-12"}]
    h = RunHealth("t")
    alerts = cl.collect_alerts([_contract(kd)], TODAY, h)
    assert [a["label"] for a in alerts] == ["ok"]
    assert h.exit_code() == 2


def test_overdue_always_emails_upcoming_only_on_milestones(cl):
    kd = [{"label": "old", "date": "2026-09-01"},
          {"label": "d14", "date": "2026-11-24"},   # milestone
          {"label": "d12", "date": "2026-11-22"},   # neither
          {"label": "opens", "date": "2026-12-10", "reminder_days": 30}]  # window opens today
    sent = [a["label"] for a in cl.due_for_email(cl.collect_alerts([_contract(kd)], TODAY))]
    assert sent == ["old", "d14", "opens"] or sorted(sent) == sorted(["old", "d14", "opens"])


def test_body_has_an_overdue_section(cl):
    kd = [{"label": "old", "date": "2026-09-01"}]
    body = cl.build_body(cl.collect_alerts([_contract(kd)], TODAY))
    assert body.startswith("OVERDUE") and "OVERDUE by 70d" in body


def _profile(monkeypatch, profile):
    import core.config_loader as cfg
    monkeypatch.setattr(cfg, "get_config", lambda name: profile)


def test_alert_is_sent_to_the_admin_address(cl, monkeypatch):
    import core.providers.mail as mail
    sent = {}

    class P:
        def send_message(self, **kw):
            sent.update(kw)

    monkeypatch.setattr(mail, "get_mail_provider", lambda purpose=None: P())
    _profile(monkeypatch, {"admin_email": "admin@example.com"})
    h = RunHealth("t")
    alerts = cl.collect_alerts([_contract([{"label": "old", "date": "2026-09-01"}])], TODAY)
    assert cl.send_alerts(alerts, h) is True
    assert sent["to"] == "admin@example.com" and "OVERDUE" in sent["subject"]
    assert h.exit_code() == 0


def test_undeliverable_alert_exits_2(cl, monkeypatch):
    import core.providers.mail as mail

    def boom(purpose=None):
        raise RuntimeError("auth")

    monkeypatch.setattr(mail, "get_mail_provider", boom)
    _profile(monkeypatch, {"admin_email": "admin@example.com"})
    h = RunHealth("t")
    assert cl.send_alerts([{"overdue": True, "counterparty": "c", "type": "t", "label": "l",
                            "date": "2026-09-01", "days_until": -70}], h) is False
    assert h.exit_code() == 2


def test_no_admin_address_exits_2(cl, monkeypatch):
    _profile(monkeypatch, {})
    h = RunHealth("t")
    assert cl.send_alerts([], h) is False
    assert h.exit_code() == 2
