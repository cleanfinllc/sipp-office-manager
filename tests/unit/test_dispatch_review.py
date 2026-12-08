"""The dispatch reviewer judges and flags — it never decides.

Grouping and vendor choice are deterministic code; the LLM reviews a visit
before its draft is created and may flag a wrong vendor, a bad grouping or a
duplicate. These tests pin the contract: a flag is recorded, a failure is
"unavailable" (never a pass, never a block), and nothing in the reviewer can
write to the database, touch mail, or feed a vendor choice back into dispatch.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "om-manager" / "scripts"
REVIEW = SCRIPTS / "dispatch_review.py"
DISPATCH = SCRIPTS / "3-dispatch.py"


@pytest.fixture(scope="module")
def dr():
    spec = importlib.util.spec_from_file_location("dispatch_review_t", REVIEW)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


VENDOR = {"company_name": "Summit Solar", "specialty": "O&M/Service"}
SITE_VENDORS = [{"company_name": "Summit Solar", "specialty": "O&M/Service"},
                {"company_name": "Acme Pest", "specialty": "Vegetation/Pest Control"}]
WASPS = {"incident_id": 272, "ae_site_name": "Pine Hollow", "ae_inverter_name": "SITE",
         "work_category": "Vegetation/Pest Control", "fault_type": "Wasps",
         "fault_details": "", "origin": "vendor_email"}


def test_flags_are_normalised(dr):
    out = dr.review_visit(VENDOR, [WASPS], [], SITE_VENDORS, llm=lambda s, u: {
        "ok": False, "flags": [{"type": "wrong_vendor", "detail": "Wasps sent to O&M",
                                "suggested_vendor": "Acme Pest"}]})
    assert out == {"ok": False, "flags": [{"type": "wrong_vendor",
                                           "detail": "Wasps sent to O&M",
                                           "suggested_vendor": "Acme Pest"}]}
    assert "suggest Acme Pest" in dr.format_flags(out)


def test_flags_win_over_a_contradictory_ok(dr):
    out = dr.normalise({"ok": True, "flags": [{"type": "duplicate", "detail": "same wasps"}]})
    assert out["ok"] is False


def test_unknown_flag_type_becomes_other_and_empty_detail_is_dropped(dr):
    out = dr.normalise({"ok": False, "flags": [{"type": "weird", "detail": "x"},
                                               {"type": "duplicate", "detail": ""}]})
    assert out == {"ok": False, "flags": [{"type": "other", "detail": "x",
                                           "suggested_vendor": None}]}


@pytest.mark.parametrize("raw", [None, [], "nope", {"flags": []}])
def test_an_unusable_answer_is_unavailable_not_a_pass(dr, raw):
    assert dr.review_visit(VENDOR, [WASPS], [], SITE_VENDORS, llm=lambda s, u: raw) is None
    assert dr.format_flags(None) == "review unavailable"


def test_a_raising_model_is_unavailable(dr):
    def boom(s, u):
        raise RuntimeError("quota")
    assert dr.review_visit(VENDOR, [WASPS], [], SITE_VENDORS, llm=boom) is None


def test_input_carries_the_site_vendor_list_and_open_visit(dr):
    seen = {}
    dr.review_visit(VENDOR, [WASPS], [dict(WASPS, incident_id=234)], SITE_VENDORS,
                    llm=lambda s, u: seen.setdefault("u", u) and None)
    assert "Acme Pest" in seen["u"] and "TKT-00234" in seen["u"]


def _names(path):
    return {n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", None)
            for n in ast.walk(ast.parse(path.read_text()))}


def test_reviewer_cannot_write_or_send():
    names = _names(REVIEW)
    for forbidden in ("execute", "commit", "create_draft", "send_message",
                      "get_connection", "get_mail_provider"):
        assert forbidden not in names, f"dispatch_review must not call {forbidden}"


def test_dispatch_never_acts_on_a_suggested_vendor():
    """The suggestion is shown to a human; dispatch must not route by it."""
    src = DISPATCH.read_text()
    assert "suggested_vendor" not in src


def test_status_email_leads_with_review_flags(monkeypatch):
    spec = importlib.util.spec_from_file_location("dispatch3_status", DISPATCH)
    d3 = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPTS))
    spec.loader.exec_module(d3)
    flags = [{"incident_id": 400, "to_email": "pest@example.com",
              "notes": "wrong_vendor: inverter fault sent to pest control"}]
    subject, body = d3.compose_dispatch_status_email([], [], [], [], {"mode": "production",
                                                     "email": {}}, review_flags=flags)
    assert "1 REVIEW FLAG(S)" in subject
    assert body.startswith("!! DISPATCH REVIEW FLAGS")
    assert "TKT-00400" in body and "wrong_vendor" in body
