"""Internal mail is prefixed; outbound drafts are not.

The prefix exists so one Gmail filter can route the whole platform to a label.
That only works if it is applied everywhere internal and nowhere outbound — a
vendor or offtaker receiving "SIPP - ..." leaks an internal convention into
customer-facing mail, and an unprefixed internal report silently escapes the
label it was supposed to land in.

The dividing line is the transport, not a naming convention each call site has
to remember: ``send_message`` goes to the admin address, ``create_draft`` is
reviewed by a human and sent onward. Both GmailProvider and MicrosoftProvider
apply ``internal_subject()`` in ``send_message`` ONLY, never in
``create_draft``.

NOTE (2026-08-11, backlog W9): this file was deleted in ``273d8ef`` (W3.6)
along with the legacy ``core/providers/email/`` package it tested. It is
restored here, ported to the MailProvider protocol that replaced it. The
behavioral invariants are unchanged.
"""
from __future__ import annotations

import base64
import re
from email import message_from_bytes
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]


# ── the helper ──────────────────────────────────────────────────────────────

def _configured_prefix() -> str:
    """The tenant's own prefix, from the resolver — never the literal.

    CLAUDE.md's rule for this repo: derive expectations from whatever
    config_loader returns, so the suite is valid against a real tenant AND the
    sanitized template. These assertions hardcoded "SIPP - " and passed only
    because this deployment happens to configure exactly the default.
    """
    from core.email_subject import internal_subject
    return internal_subject("x")[: -len("x")]


def test_prefix_is_applied():
    from core.email_subject import internal_subject
    prefix = _configured_prefix()
    assert prefix, "no internal_subject_prefix resolved — check company-profile"
    assert internal_subject("AR Checker — March").startswith(prefix)


def test_prefix_is_idempotent():
    """Applied centrally in send_message AND at call sites that build their own
    subject — double application would produce 'SIPP - SIPP - ' and break the
    very filter this feeds."""
    from core.email_subject import internal_subject
    once = internal_subject("Entity Calendar — 2 filing(s) OVERDUE")
    assert internal_subject(once) == once


def test_prefix_comes_from_config(monkeypatch):
    import core.email_subject as es
    monkeypatch.setattr(es, "internal_subject_prefix", lambda: "ACME >> ")
    assert es.internal_subject("Report") == "ACME >> Report"


def test_empty_prefix_disables_prefixing(monkeypatch):
    import core.email_subject as es
    monkeypatch.setattr("core.config_loader.get_config",
                        lambda name: {"internal_subject_prefix": ""})
    assert es.internal_subject("Report") == "Report"


def test_missing_config_falls_back_to_default_rather_than_nothing(monkeypatch):
    """A config read that fails must not silently drop the prefix — that would
    scatter mail out of its label with no error."""
    import core.email_subject as es
    monkeypatch.setattr("core.config_loader.get_config",
                        lambda name: (_ for _ in ()).throw(RuntimeError("no config")))
    assert es.internal_subject_prefix() == es.DEFAULT_PREFIX


# ── the transport boundary: GmailProvider ───────────────────────────────────

def _gmail_sent_subject(monkeypatch, method, **kw):
    captured = {}

    svc = MagicMock()
    svc.users().messages().send().execute.return_value = {"id": "m1"}
    svc.users().drafts().create().execute.return_value = {
        "id": "d1", "message": {"id": "m2"}}

    def capture_raw(userId, body):
        # raw is base64url of the RFC822 bytes — decode and parse the subject.
        # Gmail already pads: re-pad only to a multiple of 4.
        raw = body["raw"]
        m = message_from_bytes(
            base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        captured["subject"] = m["Subject"]
        # The provider calls .execute() on the returned resource — return a
        # resource-like whose execute() yields the send/draft id.
        return MagicMock(execute=MagicMock(return_value={"id": "m1"}))
    if method == "send_message":
        svc.users().messages().send.side_effect = capture_raw
    else:
        svc.users().drafts().create.side_effect = lambda userId, body: capture_raw(
            userId, body["message"])

    from core.providers.mail.gmail_provider import GmailProvider
    p = GmailProvider(service=svc)
    getattr(p, method)(to=["a@b.com"], subject="Weekly Report", body="x", **kw)
    return captured["subject"]


def test_gmail_send_message_prefixes(monkeypatch):
    """The prefix must reach the wire: capture the MIME actually handed to
    Gmail and assert the Subject header carries it."""
    assert _gmail_sent_subject(monkeypatch, "send_message").startswith(
        _configured_prefix())


def test_gmail_create_draft_does_not_prefix(monkeypatch):
    """Vendor dispatch and PPA invoices go out as drafts. They must reach the
    counterparty with the subject the agent wrote."""
    assert _gmail_sent_subject(monkeypatch, "create_draft") == "Weekly Report"


def _code_block(block: str) -> str:
    """Strip docstrings and comments from a source block so a guard about
    CALLING internal_subject does not trip on prose that mentions it."""
    import re as _re
    out = _re.sub(r'("""|\'\'\')(?:.|\n)*?\1', "", block)
    return _re.sub(r"#.*", "", out)


def test_gmail_provider_create_draft_never_calls_internal_subject():
    """Source-level pin of the structural rule: create_draft must not call
    internal_subject, so a draft can never pick up the prefix."""
    src = (ROOT / "core/providers/mail/gmail_provider.py").read_text()
    draft_block = re.search(r"def create_draft\(.*?(?=\n    def |\Z)", src, re.S)
    assert draft_block, "create_draft not found in gmail_provider.py"
    assert "internal_subject(" not in _code_block(draft_block.group(0))


# ── the transport boundary: MicrosoftProvider ───────────────────────────────

def _install_msgraph_fakes(monkeypatch):
    """Fake the msgraph model modules imported inside the provider.

    Same shape as test_provider_abstractions' fake: BodyType members are
    Pascal-case (Text/Html). We only need Message/ItemBody/BodyType plus the
    send_mail request body."""
    fake_models = {
        "msgraph": ModuleType("msgraph"),
        "msgraph.generated": ModuleType("msgraph.generated"),
        "msgraph.generated.models": ModuleType("msgraph.generated.models"),
        "msgraph.generated.models.message": ModuleType("msgraph.generated.models.message"),
        "msgraph.generated.models.recipient": ModuleType("msgraph.generated.models.recipient"),
        "msgraph.generated.models.email_address": ModuleType("msgraph.generated.models.email_address"),
        "msgraph.generated.models.item_body": ModuleType("msgraph.generated.models.item_body"),
        "msgraph.generated.models.body_type": ModuleType("msgraph.generated.models.body_type"),
        "msgraph.generated.models.file_attachment": ModuleType("msgraph.generated.models.file_attachment"),
        "msgraph.generated.users": ModuleType("msgraph.generated.users"),
        "msgraph.generated.users.item": ModuleType("msgraph.generated.users.item"),
        "msgraph.generated.users.item.send_mail": ModuleType("msgraph.generated.users.item.send_mail"),
        "msgraph.generated.users.item.send_mail.send_mail_post_request_body":
            ModuleType("msgraph.generated.users.item.send_mail.send_mail_post_request_body"),
    }

    class _Message:
        def __init__(self):
            self.subject = None
            self.body = None
            self.to_recipients = None
            self.attachments = None

    class _Recipient:
        def __init__(self, email_address=None):
            self.email_address = email_address

    class _EmailAddress:
        def __init__(self, address=None):
            self.address = address

    class _ItemBody:
        def __init__(self, content=None, content_type=None):
            self.content = content
            self.content_type = content_type

    class _BodyType:
        Text = "text"
        Html = "html"

    class _FileAttachment:
        def __init__(self):
            self.name = None
            self.content_type = None
            self.content_bytes = None

    class _SendMailPostRequestBody:
        # Mirrors the real SDK surface: `save_to_sent_items` exists there and
        # the provider sets it. A fake missing the field would still "work"
        # (Python creates it on assignment) and would prove nothing — the
        # failure mode CLAUDE.md records for the Graph fakes.
        def __init__(self):
            self.message = None
            self.save_to_sent_items = None

    fake_models["msgraph.generated.models.message"].Message = _Message
    fake_models["msgraph.generated.models.recipient"].Recipient = _Recipient
    fake_models["msgraph.generated.models.email_address"].EmailAddress = _EmailAddress
    fake_models["msgraph.generated.models.item_body"].ItemBody = _ItemBody
    fake_models["msgraph.generated.models.body_type"].BodyType = _BodyType
    fake_models["msgraph.generated.models.file_attachment"].FileAttachment = _FileAttachment
    fake_models["msgraph.generated.users.item.send_mail.send_mail_post_request_body"].SendMailPostRequestBody = _SendMailPostRequestBody

    import sys
    for name, mod in fake_models.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return _SendMailPostRequestBody


def _microsoft_subjects(monkeypatch):
    """Drive one send and one draft through a fake Graph client; return both
    rendered subjects in order [send, draft]."""
    _install_msgraph_fakes(monkeypatch)

    sent = {}
    drafts = {}


    class _MessagesBuilder:
        async def post(self, body):
            drafts["message"] = body
            return type("Created", (), {"id": "m2"})()

    class _Me:
        messages = _MessagesBuilder()

        class send_mail:
            @staticmethod
            async def post(request_body):
                sent["message"] = request_body.message
                return None

    client = MagicMock()
    client.me = _Me()

    # Drive the REAL bridge. This used to replace `_run` with
    # `asyncio.run(awaitable)`, which cannot start inside a running loop — so
    # once pytest-playwright had run, this test died on the substitute rather
    # than on anything it was testing. The bridge owns its own thread and
    # resolves these native coroutines from anywhere.

    from core.providers.mail.microsoft_provider import MicrosoftProvider
    p = MicrosoftProvider(client=client)
    p.send_message(to=["a@b.com"], subject="Weekly Report", body="x")
    p.create_draft(to=["v@vendor.com"], subject="O&M Dispatch — Site", body="x")
    return sent["message"].subject, drafts["message"].subject


def test_microsoft_send_prefixes_and_draft_does_not(monkeypatch):
    send_subject, draft_subject = _microsoft_subjects(monkeypatch)
    assert send_subject.startswith(_configured_prefix())
    assert draft_subject == "O&M Dispatch — Site"


def test_microsoft_provider_create_draft_never_calls_internal_subject():
    src = (ROOT / "core/providers/mail/microsoft_provider.py").read_text()
    draft_block = re.search(r"def create_draft\(.*?(?=\n    def |\Z)", src, re.S)
    assert draft_block, "create_draft not found in microsoft_provider.py"
    assert "internal_subject(" not in _code_block(draft_block.group(0))


# ── repo-wide guards ────────────────────────────────────────────────────────

INTERNAL_SENDERS = [
    "modules/bank-downloader/scripts/run-monthly.py",
    "modules/ap-checker/scripts/run-ap-checker.py",
    "modules/om-manager/scripts/4-monitor-threads.py",
    "modules/om-manager/scripts/run-om-manager.py",
    "modules/om-manager/scripts/5-report.py",
    "modules/cash-management/scripts/3-email-report.py",
    "modules/ar-checker/scripts/run-ar-check.py",
    "modules/ppa-invoicing/scripts/run-pipeline.py",
    "modules/ppa-invoicing/scripts/3-download-and-send-invoices.py",
    "modules/file-renamer/rename-workflow.py",
    "modules/entity-calendar/scripts/scrape-incorp.py",
]


@pytest.mark.parametrize("rel", INTERNAL_SENDERS)
def test_internal_senders_route_their_subject_through_the_helper(rel):
    src = (ROOT / rel).read_text()
    assert "internal_subject(" in src, f"{rel} builds an internal subject without the helper"


@pytest.mark.parametrize("rel", INTERNAL_SENDERS)
def test_no_hardcoded_legacy_prefix(rel):
    """The old ad-hoc 'SIPP | ' convention is replaced by the config value."""
    assert "SIPP | " not in (ROOT / rel).read_text(), (
        f"{rel} still hardcodes 'SIPP | ' — use internal_subject()")


# The vendor-dispatch subject is pinned in
# `tests/unit/test_mail_provider_draft_never_sends.py`, which IMPORTS
# `3-dispatch.py` and asserts on the string `vendor_dispatch_subject()` actually
# renders. It is deliberately not duplicated here.
#
# A weaker duplicate did live here and was removed: it matched the function with
# `...return\s+\(f...` and then asserted on `group(0).split("return")[0]` — every
# line EXCEPT the return expression that builds the subject. Reinstating
# `SIPP | ` inside the f-string left it green (mutation-checked), so it repeated
# the exact mistake CLAUDE.md records for this area: assert on what the recipient
# sees, not on how the code was written.
