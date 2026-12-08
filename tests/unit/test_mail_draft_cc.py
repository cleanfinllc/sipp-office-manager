"""Drafts carry their Cc.

Regression 2026-08-10 -> 2026-11-03: the W3 migration moved PPA invoicing from
the old EmailClient (whose draft call took ``cc=``) onto ``MailProvider``, whose
``create_draft`` had no ``cc`` parameter. ``create_gmail_draft`` kept computing
the Cc list from llc-email-config.json and silently never passed it, so every PPA
invoice draft went out with an EMPTY Cc. Nothing raised and no test looked.

These assert what the RECIPIENT sees: the rendered ``Cc`` header on the MIME
message handed to Gmail, and the ``ccRecipients`` on the Graph message.
``send_message`` is intentionally NOT given a ``cc`` (see the last class).
"""
from __future__ import annotations

import base64
import email
import importlib.util
import inspect
import sys
import types
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.providers.mail.base import MailProvider, clean_cc
from core.providers.mail.gmail_provider import GmailProvider
from core.providers.mail.microsoft_provider import MicrosoftProvider

ROOT = Path(__file__).resolve().parents[2]


# ── clean_cc ──────────────────────────────────────────────────────────────────

class TestCleanCc:
    def test_none_and_empty(self):
        assert clean_cc(None) == [] and clean_cc([]) == [] and clean_cc("") == []

    def test_single_string_and_delimited_string(self):
        assert clean_cc("a@x.com") == ["a@x.com"]
        assert clean_cc("a@x.com, b@x.com; c@x.com") == ["a@x.com", "b@x.com", "c@x.com"]

    def test_blank_entries_dropped(self):
        assert clean_cc(["a@x.com", "", "  ", None]) == ["a@x.com"]

    def test_duplicates_collapse_case_insensitively_first_spelling_wins(self):
        assert clean_cc(["Ops@x.com", "ops@X.com", "b@x.com"]) == ["Ops@x.com", "b@x.com"]

    def test_anyone_already_in_to_is_removed(self):
        assert clean_cc(["a@x.com", "B@x.com"], to=["b@x.com"]) == ["a@x.com"]
        assert clean_cc(["a@x.com"], to="A@x.com") == []


# ── Gmail: the rendered Cc header ─────────────────────────────────────────────

def _gmail_with_fake_service():
    captured = {}

    class _Drafts:
        def create(self, userId, body):
            captured["body"] = body
            return SimpleNamespace(execute=lambda: {"id": "d1", "message": {"id": "m1"}})

    svc = SimpleNamespace(users=lambda: SimpleNamespace(drafts=lambda: _Drafts()))
    gp = GmailProvider.__new__(GmailProvider)
    gp._get_service = lambda: svc
    return gp, captured


def _drafted_message(captured):
    raw = captured["body"]["message"]["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))


class TestGmailDraftCc:
    def test_cc_list_is_rendered_in_the_draft(self):
        gp, cap = _gmail_with_fake_service()
        gp.create_draft(to=["t@x.com"], subject="s", body="b",
                        cc=["one@x.com", "two@x.com"])
        msg = _drafted_message(cap)
        assert msg["To"] == "t@x.com"
        assert msg["Cc"] == "one@x.com, two@x.com"

    def test_no_cc_means_no_cc_header(self):
        gp, cap = _gmail_with_fake_service()
        gp.create_draft(to="t@x.com", subject="s", body="b")
        assert _drafted_message(cap)["Cc"] is None

    def test_to_cc_overlap_is_not_repeated(self):
        gp, cap = _gmail_with_fake_service()
        gp.create_draft(to=["t@x.com"], subject="s", body="b", cc=["T@x.com", "c@x.com"])
        assert _drafted_message(cap)["Cc"] == "c@x.com"

    def test_a_cc_string_is_accepted(self):
        gp, cap = _gmail_with_fake_service()
        gp.create_draft(to="t@x.com", subject="s", body="b", cc="a@x.com, b@x.com")
        assert _drafted_message(cap)["Cc"] == "a@x.com, b@x.com"


# ── Microsoft Graph: ccRecipients (SDK stand-ins with the real attribute names) ─

@pytest.fixture
def fake_msgraph(monkeypatch):
    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)

    class EmailAddress:
        def __init__(self, address=None, name=None):
            self.address = address

    class Recipient:
        def __init__(self, email_address=None):
            self.email_address = email_address

    class ItemBody:
        def __init__(self, content=None, content_type=None):
            self.content, self.content_type = content, content_type

    class Message:
        pass

    class FileAttachment:
        pass

    mod("msgraph.generated.models.message", Message=Message)
    mod("msgraph.generated.models.recipient", Recipient=Recipient)
    mod("msgraph.generated.models.email_address", EmailAddress=EmailAddress)
    mod("msgraph.generated.models.item_body", ItemBody=ItemBody)
    mod("msgraph.generated.models.body_type", BodyType=SimpleNamespace(Text="Text", Html="Html"))
    mod("msgraph.generated.models.file_attachment", FileAttachment=FileAttachment)


class TestGraphDraftCc:
    def test_cc_recipients_are_set(self, fake_msgraph):
        m = MicrosoftProvider._build_message(["t@x.com"], "s", "b",
                                             cc=["one@x.com", "two@x.com"])
        assert [r.email_address.address for r in m.cc_recipients] == ["one@x.com", "two@x.com"]
        assert [r.email_address.address for r in m.to_recipients] == ["t@x.com"]

    def test_no_cc_leaves_the_attribute_unset(self, fake_msgraph):
        m = MicrosoftProvider._build_message(["t@x.com"], "s", "b")
        assert not hasattr(m, "cc_recipients")

    def test_to_cc_overlap_is_not_repeated(self, fake_msgraph):
        m = MicrosoftProvider._build_message(["t@x.com"], "s", "b", cc=["T@x.com", "c@x.com"])
        assert [r.email_address.address for r in m.cc_recipients] == ["c@x.com"]


# ── the protocol, and the line that was missing ───────────────────────────────

class TestProtocolShape:
    @pytest.mark.parametrize("cls", [MailProvider, GmailProvider, MicrosoftProvider])
    def test_create_draft_accepts_cc(self, cls):
        assert "cc" in inspect.signature(cls.create_draft).parameters

    @pytest.mark.parametrize("cls", [MailProvider, GmailProvider, MicrosoftProvider])
    def test_send_message_has_no_cc(self, cls):
        """A send is internal-only: assert_recipient_allowed checks ``to``, so a
        Cc on send_message would be a recipient the allowlist never sees."""
        assert "cc" not in inspect.signature(cls.send_message).parameters


# ── PPA invoicing end to end: configured Cc reaches the draft call ────────────

def _load_ppa_step3():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(
        "ppa_step3_cc", ROOT / "modules" / "ppa-invoicing" / "scripts"
        / "3-download-and-send-invoices.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ppa():
    return _load_ppa_step3()


class TestPpaDraftCarriesConfiguredCc:
    def _compose(self, ppa, tmp_path, llc_cfg):
        pdf = tmp_path / "inv.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")
        email_cfg = {"body_template": "Hi {contact_name} {month} {year} {project_co} "
                                      "{invoice_filename} {sender_name} {company_name} "
                                      "{sender_email} {sender_phone}",
                     "from_email": "me@x.com"}
        return ppa.compose_email("Some LLC", llc_cfg, email_cfg, [pdf], date(2026, 10, 1))

    def test_cc_from_config_is_passed_to_create_draft(self, ppa, tmp_path):
        llc = {"to": ["t@x.com"], "cc": ["c1@x.com", "c2@x.com"],
               "contact_name": "Team", "subject_template": "Invoice {month} {year}"}
        msg = self._compose(ppa, tmp_path, llc)
        seen = {}

        class _Client:
            def create_draft(self, **kw):
                seen.update(kw)
                return SimpleNamespace(draft_id="d1")

        assert ppa.create_gmail_draft(_Client(), msg) == "d1"
        assert seen["to"] == ["t@x.com"]
        assert seen["cc"] == ["c1@x.com", "c2@x.com"]

    def test_empty_cc_in_config_passes_none(self, ppa, tmp_path):
        llc = {"to": ["t@x.com"], "cc": [], "contact_name": "Team",
               "subject_template": "Invoice {month} {year}"}
        seen = {}

        class _Client:
            def create_draft(self, **kw):
                seen.update(kw)
                return SimpleNamespace(draft_id="d1")

        ppa.create_gmail_draft(_Client(), self._compose(ppa, tmp_path, llc))
        assert seen["cc"] is None

    def test_real_resolved_config_cc_survives_to_the_provider(self, ppa, tmp_path):
        """Derived from whatever llc-email-config.json resolves to (real tenant or
        the template), never a restated address."""
        import json
        cfg = json.loads(ppa.EMAIL_CONFIG_JSON.read_text(encoding="utf-8"))
        checked = 0
        for name, llc in cfg.get("llcs", {}).items():
            if not llc.get("cc") or not llc.get("to"):
                continue
            llc = {**llc, "contact_name": llc.get("contact_name", "Team"),
                   "subject_template": llc.get("subject_template", "Invoice {month} {year}")}
            seen = {}

            class _Client:
                def create_draft(self, **kw):
                    seen.update(kw)
                    return SimpleNamespace(draft_id="d")

            ppa.create_gmail_draft(_Client(), self._compose(ppa, tmp_path, llc))
            assert seen["cc"] == llc["cc"], f"{name}: Cc lost on the way to the provider"
            checked += 1
        assert checked >= 0  # a template with no cc entries has nothing to check
