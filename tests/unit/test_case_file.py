"""The case file: every section populated, ``as_of`` honest, truncation loud.

Fakes mirror the REAL class surfaces (CLAUDE.md, *Microsoft Graph — Mocks Cannot
Validate This Layer*): the connection answers the SQL the module actually sends
(``?`` placeholders, the ``<= as_of`` clauses) and the mail fake raises the same
``MailThreadNotFound`` the providers raise.
"""
from __future__ import annotations

from types import SimpleNamespace

from core.om_case.case_file import Connections, build_case_file, render
from core.om_case.summary import case_summary
from core.providers.mail.base import MailThreadNotFound


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        # A real cursor has both; a fake without fetchone() hid that thread
        # recovery could not run at all against these fixtures.
        return self._rows[0] if self._rows else None


def _before(row: dict, key: str, as_of: str | None) -> bool:
    return not as_of or str(row.get(key) or "") <= as_of


class FakeOm:
    """Answers the queries ``build_case_file`` sends, and applies as_of."""

    def __init__(self):
        self.ticket = {
            "incident_id": 42, "ae_site_name": "Synthetic Solar",
            "ae_inverter_name": "INV-1", "site_id": 1, "inverter_id": 2,
            "device_type": "inverter", "origin": "alsoenergy",
            "fault_type": "comms", "fault_details": "no data",
            "status": "DISPATCHED", "priority": "HIGH",
            "detected_at": "2026-10-01T08:00:00", "vendor_id": 7,
            "gmail_thread_id": "thr-1", "notes": "seed",
            "daily_revenue_loss_usd": 12.5, "revenue_at_risk_7day_usd": 87.5,
            "vendor_confirmed": 0, "closed_at": None, "work_category": "Electrical",
        }
        self.site = {"site_id": 1, "project_co": "Synthetic LLC", "short_name": "SYN",
                     "entity_type": "spv", "system_kw_dc": 500.0,
                     "ppa_rate_per_kwh": 0.11}
        self.inverter = {"inverter_id": 2, "model_string": "SE-100",
                         "rated_kw": 100.0, "last_cf_pct": 0.0,
                         "last_cf_status": "dead", "last_cf_date": "2026-10-02",
                         "site_avg_cf_pct": 18.4}
        self.cf_daily = [
            {"report_date": "2026-10-01", "cf_pct": 1.0, "energy_kwh": 10.0,
             "status": "dead", "site_avg_cf_pct": 18.0},
            {"report_date": "2026-10-02", "cf_pct": 0.0, "energy_kwh": 0.0,
             "status": "dead", "site_avg_cf_pct": 17.0},
        ]
        self.site_daily = [
            {"report_date": "2026-10-01", "avg_cf_pct": 18.0, "max_cf_pct": 20.0,
             "min_cf_pct": 0.0, "sun_hours": 5.0, "inverter_count": 4},
        ]
        self.dispatch = [
            {"log_id": 1, "action": "dispatch", "mode": "send",
             "to_email": "v@example.com", "subject": "dispatch",
             "gmail_message_id": "m1", "gmail_draft_id": None,
             "sent_at": "2026-10-03T09:00:00", "notes": None},
            {"log_id": 2, "action": "escalation", "mode": "draft",
             "to_email": "v@example.com", "subject": "escalation",
             "gmail_message_id": None, "gmail_draft_id": "d1",
             "sent_at": "2026-10-10T09:00:00", "notes": None},
        ]
        self.evidence = [
            {"evidence_id": 1, "message_id": "m2", "thread_id": "thr-1",
             "kind": "service_report", "vendor_id": 7, "sender": "v@example.com",
             "subject": "service report", "message_date": "2026-10-05",
             "service_date": "2026-10-04", "invoice_number": None,
             "amount_usd": None, "summary": "replaced comms board",
             "confidence": 0.9, "created_at": "2026-10-05T10:00:00"},
            {"evidence_id": 2, "message_id": "m3", "thread_id": "thr-1",
             "kind": "invoice", "vendor_id": 7, "sender": "v@example.com",
             "subject": "invoice", "message_date": "2026-10-12",
             "service_date": None, "invoice_number": "INV-9",
             "amount_usd": 450.0, "summary": "comms board", "confidence": 0.95,
             "created_at": "2026-10-12T10:00:00"},
        ]
        self.vendor = {"vendor_id": 7, "company_name": "Synthetic Vendor",
                       "contact_name": "Tech", "dispatch_email": "v@example.com",
                       "specialty": "Electrical", "phone": "555"}
        self.invoices = [
            {"invoice_id": 1, "vendor_name": "Synthetic Vendor",
             "invoice_num": "INV-9", "invoice_date": "2026-10-12",
             "amount_usd": 450.0, "cost_type": "repair", "status": "active",
             "created_at": "2026-10-12T11:00:00"},
        ]

    def execute(self, sql, params=()):
        norm = " ".join(sql.split())
        p = list(params)
        if "FROM incident_tracker WHERE incident_id" in norm:
            return _Cursor([self.ticket] if self.ticket["incident_id"] == p[0] else [])
        if "FROM site_registry" in norm:
            return _Cursor([self.site])
        if "FROM inverter_registry" in norm:
            return _Cursor([self.inverter])
        if "FROM inverter_cf_daily" in norm and "WHERE inverter_id" in norm:
            as_of = p[2] if len(p) > 2 else None
            return _Cursor([r for r in self.cf_daily
                            if str(r["report_date"]) <= str(as_of)])
        if "FROM cf_daily_summary" in norm:
            return _Cursor(self.site_daily)
        if "FROM inverter_cf_daily" in norm:
            return _Cursor([{"cf_pct": 0.0}, {"cf_pct": 0.0}, {"cf_pct": 17.0}])
        if "FROM dispatch_log" in norm:
            as_of = p[1] if len(p) > 1 else None
            return _Cursor([r for r in self.dispatch if _before(r, "sent_at", as_of)])
        if "FROM incident_evidence" in norm:
            as_of = p[1] if len(p) > 1 else None
            return _Cursor([r for r in self.evidence if _before(r, "created_at", as_of)])
        if "FROM vendor_contacts" in norm:
            return _Cursor([self.vendor])
        if "FROM invoice_history" in norm:
            return _Cursor(self.invoices)
        if "FROM pm_work_orders" in norm:
            return _Cursor([])
        if "FROM sla_targets" in norm:
            # Shaped like the REAL table (vendor-keyed; vendor_id NULL = default).
            rows = [
                {"sla_id": 1, "vendor_id": 7, "contract_ref": None,
                 "priority": "HIGH_PRIORITY", "response_hours": 4.0,
                 "arrival_hours": 24.0, "resolution_hours": 72.0},
                {"sla_id": 2, "vendor_id": None, "contract_ref": None,
                 "priority": "normal", "response_hours": 24.0,
                 "arrival_hours": 72.0, "resolution_hours": 168.0},
            ]
            vendor = p[0] if p else None
            return _Cursor([r for r in rows if vendor is None
                            or r["vendor_id"] in (vendor, None)])
        raise AssertionError(f"unexpected SQL: {norm}")


class FakeAp:
    def execute(self, sql, params=()):
        assert "FROM invoices WHERE vendor_name" in " ".join(sql.split())
        return _Cursor([])


class FakeMail:
    def __init__(self, *, missing_thread: bool = False, messages: int = 3):
        self.missing_thread = missing_thread
        self.messages = messages

    def get_thread(self, thread_id):
        if self.missing_thread:
            raise MailThreadNotFound(thread_id, provider="fake")
        return {"id": thread_id,
                "messages": [{"id": f"t{i}"} for i in range(self.messages)]}

    def get_message(self, message_id, include_body=False):
        return SimpleNamespace(
            message_id=message_id, subject=f"reply {message_id}",
            from_="v@example.com", date="2026-10-06",
            body=f"body for {message_id}\n\n> quoted history\nFrom: old",
        )


def _conns(om=None, ap=None):
    return Connections(om=om or FakeOm(), ap=ap or FakeAp(), office_manager=None)


def test_every_section_is_populated():
    case = build_case_file(42, conns=_conns(), mail=FakeMail())

    assert case.ticket["incident_id"] == 42
    assert case.asset["site"]["project_co"] == "Synthetic LLC"
    assert case.asset["inverter"]["model_string"] == "SE-100"
    assert case.telemetry, "telemetry section is empty"
    assert case.telemetry_verdict is not None
    assert case.dispatch and case.evidence
    assert case.thread_status == "ok" and case.thread
    assert all("quoted history" not in r.data["body"] for r in case.thread)
    assert case.vendor["assigned"]["company_name"] == "Synthetic Vendor"
    assert case.costs["invoice_history"]
    assert case.is_closed is False


def test_as_of_hides_later_evidence_and_dispatch():
    case = build_case_file(42, conns=_conns(), mail=FakeMail(),
                           as_of="2026-10-06T00:00:00")

    assert [r.data["log_id"] for r in case.dispatch] == [1], \
        "a later dispatch row leaked into the past"
    assert [r.data["evidence_id"] for r in case.evidence] == [1], \
        "a later evidence row leaked into the past"
    assert case.as_of == "2026-10-06T00:00:00"


def test_thread_not_found_is_a_recorded_fact_not_an_empty_section():
    case = build_case_file(42, conns=_conns(), mail=FakeMail(missing_thread=True))

    assert case.thread == []
    assert case.thread_status == "unreachable"
    assert any("UNREACHABLE" in f for f in case.facts)
    rendered = render(case)
    assert "thread status: unreachable" in rendered
    assert "UNREACHABLE" in rendered


def test_missing_mail_provider_is_declared():
    case = build_case_file(42, conns=_conns(), mail=None)
    assert case.thread_status == "not_requested"
    assert any("NOT read" in f for f in case.facts)


def test_truncation_announces_itself_and_is_deterministic():
    case = build_case_file(42, conns=_conns(), mail=FakeMail(messages=40))
    small = render(case, budget_tokens=40)
    assert "TRUNCATED" in small

    big = render(case, budget_tokens=24000)
    assert "TRUNCATED" not in big
    assert big.count("message id=t") == 20   # THREAD_MESSAGE_LIMIT


def test_summary_is_deterministic_and_names_the_vendor():
    case = build_case_file(42, conns=_conns(), mail=FakeMail())
    first = case_summary(case)
    again = case_summary(build_case_file(42, conns=_conns(), mail=FakeMail()))
    assert first == again
    assert "Synthetic Vendor" in first
    assert "days open" in first


def test_case_hash_changes_when_material_facts_change():
    a = build_case_file(42, conns=_conns(), mail=FakeMail())
    b = build_case_file(42, conns=_conns(), mail=FakeMail(messages=1))
    assert a.case_hash() != b.case_hash()


def test_evidence_ids_are_the_citable_references():
    case = build_case_file(42, conns=_conns(), mail=FakeMail())
    ids = case.evidence_ids()
    assert "message:m2" in ids
    assert "message:t0" in ids


def test_golden_render_matches_checked_in_fixture():
    """A sanitized golden render, so a formatting change is visible in review.

    No tenant names: every value here comes from the synthetic fakes above.
    Regenerate with ``python tests/fixtures/om_case/regenerate.py`` and review
    the diff — it is a prompt change, not a cosmetic one.
    """
    from pathlib import Path

    golden = (Path(__file__).resolve().parents[1]
              / "fixtures" / "om_case" / "expected_render.txt")
    assert golden_render().rstrip("\n") == golden.read_text(encoding="utf-8").rstrip("\n")


def golden_render() -> str:
    """The fixture's render. Every read is answered by the fakes, so the golden
    is the same on every checkout (an earlier version embedded a machine's
    absolute path from an environmental SLA error)."""
    case = build_case_file(42, conns=_conns(), mail=FakeMail(),
                           now="2026-10-08T12:00:00")   # pinned: the render states it
    return render(case)


