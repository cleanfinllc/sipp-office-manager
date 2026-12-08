"""HTML bodies survive the transport, and the senders that build one pass it.

Backlog W9.3. Two senders built a full HTML report and then handed only the
plain text to ``send_message`` — `cash-management/scripts/3-email-report.py`
(HTML built line 155, discarded at the send) and
`ppa-invoicing/scripts/run-pipeline.py`. Both had been going out as plain text
since W3.5, on every monthly run, and nothing failed.

W9.3 added ``html_body`` to the protocol and wired those call sites up — with
no test. Deleting ``html_body=html_body`` from either call site left the whole
1040-test suite green, which is the same silence the original regression hid
behind. Two layers are pinned here:

  1. the TRANSPORT renders it (Gmail multipart/alternative, Graph BodyType.Html)
  2. the CALL SITES that build HTML actually pass it

Layer 2 is a source-level guard on purpose: these senders each need real config,
a database and an authenticated mailbox to run, and the defect was never in the
rendering — it was a keyword argument nobody passed.
"""
from __future__ import annotations

import base64
import re
from email import message_from_bytes
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from core.providers.mail.base import MailAttachment

ROOT = Path(__file__).resolve().parents[2]


# ── Gmail transport ─────────────────────────────────────────────────────────


def _gmail_mime(method: str, **kw):
    """Drive send_message/create_draft and return the parsed MIME message."""
    captured: dict = {}

    def _capture(userId, body):
        raw = body["raw"] if method == "send_message" else body["message"]["raw"]
        captured["mime"] = message_from_bytes(
            base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return MagicMock(execute=MagicMock(
            return_value={"id": "m1", "message": {"id": "m2"}}))

    svc = MagicMock()
    if method == "send_message":
        svc.users().messages().send.side_effect = _capture
    else:
        svc.users().drafts().create.side_effect = _capture

    from core.providers.mail.gmail_provider import GmailProvider
    getattr(GmailProvider(service=svc), method)(
        to="a@b.com", subject="Report", body="plain text", **kw)
    return captured["mime"]


def _content_types(mime) -> list[str]:
    return [p.get_content_type() for p in mime.walk()]


@pytest.mark.parametrize("method", ["send_message", "create_draft"])
def test_gmail_html_body_produces_multipart_alternative(method):
    """Both halves: a DRAFT of an HTML report must not degrade either."""
    mime = _gmail_mime(method, html_body="<b>hi</b>")
    types = _content_types(mime)
    assert "multipart/alternative" in types
    assert "text/plain" in types and "text/html" in types

    parts = {p.get_content_type(): p.get_payload(decode=True) for p in mime.walk()
             if not p.is_multipart()}
    assert b"plain text" in parts["text/plain"]
    assert b"<b>hi</b>" in parts["text/html"]


@pytest.mark.parametrize("method", ["send_message", "create_draft"])
def test_gmail_without_html_body_stays_plain(method):
    """The default must not silently become HTML — a vendor draft assembled as
    text should stay text."""
    types = _content_types(_gmail_mime(method))
    assert "text/html" not in types
    assert "text/plain" in types


@pytest.mark.parametrize("method", ["send_message", "create_draft"])
def test_gmail_attachments_survive_alongside_html(method):
    """The alternative nests INSIDE the mixed part; attaching at the wrong level
    is how an HTML report loses either its formatting or its spreadsheet."""
    mime = _gmail_mime(method, html_body="<b>hi</b>",
                       attachments=[MailAttachment(filename="report.xlsx",
                                                   content=b"PK\x03\x04")])
    assert mime.get_content_type() == "multipart/mixed"
    alt = [p for p in mime.walk() if p.get_content_type() == "multipart/alternative"]
    assert len(alt) == 1
    assert "report.xlsx" in {p.get_filename() for p in mime.walk()}


def test_gmail_from_addr_is_set_when_given():
    """Every migrated sender used to set a From from config and lost it when
    the hand-built MIME went away."""
    mime = _gmail_mime("send_message", from_addr="reports@example.com")
    assert mime["from"] == "reports@example.com"


def test_gmail_from_addr_is_absent_by_default():
    """Omitted means 'the authenticated mailbox' — not an empty header."""
    assert _gmail_mime("send_message")["from"] is None


# ── Microsoft Graph transport ───────────────────────────────────────────────


def _install_msgraph_fakes(monkeypatch):
    """Fakes mirroring the real SDK surface.

    BodyType members are Pascal-case (``Text``/``Html``); the fake that said
    ``TEXT`` is what let a non-existent member sit in production code. The real
    enum is additionally pinned by
    `test_provider_abstractions.py::test_body_type_fake_matches_the_real_sdk_enum`.
    """
    names = [
        "msgraph", "msgraph.generated", "msgraph.generated.models",
        "msgraph.generated.models.message", "msgraph.generated.models.recipient",
        "msgraph.generated.models.email_address", "msgraph.generated.models.item_body",
        "msgraph.generated.models.body_type", "msgraph.generated.models.file_attachment",
        "msgraph.generated.users", "msgraph.generated.users.item",
        "msgraph.generated.users.item.send_mail",
        "msgraph.generated.users.item.send_mail.send_mail_post_request_body",
    ]
    mods = {n: ModuleType(n) for n in names}

    class _Message:
        def __init__(self):
            self.subject = self.body = self.to_recipients = None
            self.attachments = self.from_ = self.reply_to = None

    class _Recipient:
        def __init__(self, email_address=None):
            self.email_address = email_address

    class _EmailAddress:
        # Real msgraph EmailAddress takes address AND name (checked against the
        # installed SDK 2026-12-08); Reply-To passes the display name.
        def __init__(self, address=None, name=None):
            self.address, self.name = address, name

    class _ItemBody:
        def __init__(self, content=None, content_type=None):
            self.content, self.content_type = content, content_type

    class _BodyType:
        Text, Html = "text", "html"

    class _FileAttachment:
        def __init__(self):
            self.name = self.content_type = self.content_bytes = None

    class _SendMailPostRequestBody:
        # Mirrors the real SDK surface: `save_to_sent_items` exists there and
        # the provider sets it. A fake missing the field would still "work"
        # (Python creates it on assignment) and would prove nothing — the
        # failure mode CLAUDE.md records for the Graph fakes.
        def __init__(self):
            self.message = None
            self.save_to_sent_items = None

    mods["msgraph.generated.models.message"].Message = _Message
    mods["msgraph.generated.models.recipient"].Recipient = _Recipient
    mods["msgraph.generated.models.email_address"].EmailAddress = _EmailAddress
    mods["msgraph.generated.models.item_body"].ItemBody = _ItemBody
    mods["msgraph.generated.models.body_type"].BodyType = _BodyType
    mods["msgraph.generated.models.file_attachment"].FileAttachment = _FileAttachment
    mods["msgraph.generated.users.item.send_mail.send_mail_post_request_body"] \
        .SendMailPostRequestBody = _SendMailPostRequestBody

    import sys
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)


def _graph_messages(monkeypatch, **kw):
    """Drive one send and one draft; return both Graph Message objects."""
    _install_msgraph_fakes(monkeypatch)

    sent, drafts = {}, {}
    from core.providers.mail import microsoft_provider as mp

    class _MessagesBuilder:
        async def post(self, body):
            drafts["m"] = body
            return type("Created", (), {"id": "d1"})()

    class _Me:
        messages = _MessagesBuilder()

        class send_mail:
            @staticmethod
            async def post(request_body):
                sent["m"] = request_body.message

    client = MagicMock()
    client.me = _Me()
    # Drive the REAL bridge, not a substitute. This used to replace `_run`
    # with `asyncio.run(aw)`, which reintroduced the very fragility the bridge
    # exists to remove: it cannot start inside a running loop, so once
    # pytest-playwright had run these tests died with "asyncio.run() cannot be
    # called from a running event loop". The bridge owns its own thread and
    # resolves a plain coroutine from anywhere.

    p = mp.MicrosoftProvider(client=client)
    p.send_message(to="a@b.com", subject="Report", body="plain text", **kw)
    p.create_draft(to="v@vendor.com", subject="Dispatch", body="plain text", **kw)
    return sent["m"], drafts["m"]


def test_graph_html_body_uses_pascal_case_html(monkeypatch):
    for msg in _graph_messages(monkeypatch, html_body="<b>hi</b>"):
        assert msg.body.content_type == "html"
        assert msg.body.content == "<b>hi</b>"


def test_graph_without_html_body_stays_text(monkeypatch):
    for msg in _graph_messages(monkeypatch):
        assert msg.body.content_type == "text"
        assert msg.body.content == "plain text"


def test_graph_from_addr_is_set_when_given(monkeypatch):
    for msg in _graph_messages(monkeypatch, from_addr="reports@example.com"):
        assert msg.from_.email_address.address == "reports@example.com"


def test_graph_from_addr_is_absent_by_default(monkeypatch):
    for msg in _graph_messages(monkeypatch):
        assert msg.from_ is None


# ── the call sites ──────────────────────────────────────────────────────────

# Senders that build an HTML body. Each must hand it to the provider; passing
# only the plain text is the exact W3.5→W9.3 regression.
HTML_SENDERS = [
    "modules/cash-management/scripts/3-email-report.py",
    "modules/ppa-invoicing/scripts/run-pipeline.py",
    "modules/ap-checker/scripts/run-ap-checker.py",
    "modules/ar-checker/scripts/run-ar-check.py",
    "modules/bank-downloader/scripts/run-monthly.py",
    "modules/entity-calendar/scripts/scrape-incorp.py",
    "modules/file-renamer/rename-workflow.py",
    "modules/om-manager/scripts/run-om-manager.py",
    "modules/om-manager/scripts/4-monitor-threads.py",
    "modules/om-manager/scripts/5-report.py",
    "modules/om-manager/scripts/3-dispatch.py",
]


def _code(path: Path) -> str:
    src = path.read_text(encoding="utf-8", errors="replace")
    src = re.sub(r'("""|\'\'\')(?:.|\n)*?\1', "", src)
    return re.sub(r"#.*", "", src)


@pytest.mark.parametrize("rel", HTML_SENDERS)
def test_html_senders_build_an_html_body(rel):
    """Pins the premise of the guard below: if a sender stops building HTML,
    this fails rather than letting the html_body guard pass vacuously.

    Reads the RAW source, not `_code()`: these bodies are triple-quoted
    f-strings, which the docstring stripper would eat along with the markup.
    """
    code = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    assert re.search(r"<html|</body>|<table|<h[123]\b", code, re.I), (
        f"{rel} no longer builds an HTML body — if that is deliberate, remove "
        "it from HTML_SENDERS; otherwise the report has lost its formatting"
    )


def _html_bearing_calls(rel: str):
    """Provider calls sitting in a function that has an HTML body in hand.

    Two refinements the naive checks lacked:

    * **AST, not a substring.** `3-email-report.py` has two provider calls (send
      and draft) and ``"html_body=" in source`` is satisfied by either, so
      deleting it from just the send — the exact shape of the original defect —
      stayed green.
    * **Per FUNCTION, not per file.** `4-monitor-threads.py` sends an HTML
      summary *and* saves plain vendor drafts. Requiring html_body on every call
      in the file would demand HTML on a vendor draft, which must stay plain.
      The discriminator is whether the enclosing function actually built one: a
      local whose name contains "html", or literal markup in its body.
    """
    import ast
    src = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(src)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        segment = ast.get_source_segment(src, fn) or ""
        has_html = (re.search(r"\b\w*html\w*\s*=", segment, re.I)
                    or re.search(r"<html|</body>|<table|<h[123]\b", segment, re.I))
        if not has_html:
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("send_message", "create_draft")):
                yield fn.name, node


@pytest.mark.parametrize("rel", HTML_SENDERS)
def test_html_senders_pass_it_at_every_call_site(rel):
    calls = list(_html_bearing_calls(rel))
    assert calls, f"{rel} is listed as an HTML sender but sends no HTML"
    missing = [f"{name}:{node.lineno}" for name, node in calls
               if not any(kw.arg == "html_body" for kw in node.keywords)]
    assert not missing, (
        f"{rel} {missing}: builds an HTML body and calls the provider without "
        "html_body=, so that message goes out as plain text — the W3.5 "
        "regression, which survived for months because nothing failed"
    )


@pytest.mark.parametrize("rel", HTML_SENDERS)
def test_html_senders_do_not_pass_markup_as_the_plain_alternative(rel):
    """``body=html_body`` makes the text/plain part raw HTML source, which is
    what a plain-text client then displays."""
    code = re.sub(r"\s+", "", _code(ROOT / rel))
    assert "body=html_body,html_body=" not in code, (
        f"{rel} sends its HTML markup as the plain-text alternative; give it a "
        "real plain fallback"
    )


# ── fetch cost ──────────────────────────────────────────────────────────────
#
# Not an HTML concern, but the same shape of defect: a correct-looking call that
# quietly does far more work than the caller asked for, with nothing to notice.


def _gmail_with_list(n: int):
    """A Gmail service whose list returns n bare {id, threadId} stubs."""
    svc = MagicMock()
    svc.users().messages().list().execute.return_value = {
        "messages": [{"id": f"m{i}", "threadId": f"t{i}"} for i in range(n)]
    }
    svc.users().messages().get().execute.return_value = {
        "payload": {"headers": [{"name": "Subject", "value": "s"}]}}
    from core.providers.mail.gmail_provider import GmailProvider
    return GmailProvider(service=svc), svc


def test_unhydrated_fetch_makes_no_per_message_request():
    """Gmail's list returns ids only, so hydrating costs one extra round trip
    per message. `1-parse-alsoEnergy.py` asks for 200 and then fetches each in
    full anyway — hydrating there was 200 wasted sequential requests on the
    daily O&M run."""
    p, svc = _gmail_with_list(25)
    svc.users().messages().get.reset_mock()

    result = p.fetch_messages(query="x", max_results=25, hydrate=False)

    assert len(result.messages) == 25
    assert svc.users().messages().get.call_count == 0


def test_unhydrated_fetch_still_carries_the_thread_id():
    """Thread dedup in `6-vendor-reports.py` reads raw["threadId"]; dropping it
    would silently open one ticket per reply instead of one per conversation."""
    p, _ = _gmail_with_list(3)
    msgs = p.fetch_messages(query="x", hydrate=False).messages
    assert [m.message_id for m in msgs] == ["m0", "m1", "m2"]
    assert [m.raw["threadId"] for m in msgs] == ["t0", "t1", "t2"]


def test_hydrated_fetch_is_still_the_default():
    """Callers that read subject/from must keep getting them."""
    p, svc = _gmail_with_list(4)
    svc.users().messages().get.reset_mock()
    p.fetch_messages(query="x")
    assert svc.users().messages().get.call_count == 4


# ── header casing ───────────────────────────────────────────────────────────
#
# Found by the live Gmail suite on 2026-08-11, and unreachable by any mock: the
# provider wrote `mime["to"]` / `mime["subject"]` lowercase, Gmail stores header
# names verbatim, and `_to_message` looked them up case-sensitively as "To" /
# "Subject". So every message the platform SENT came back from fetch_messages()
# with subject="" and to=[] — while `Date` and `From`, the two headers Gmail
# adds itself, came back fine. Inbound mail was unaffected, which is why it hid.


def test_sent_headers_use_canonical_casing():
    """RFC 5322 casing, so a correspondent's client and Gmail's own metadata
    filter both see what they expect."""
    mime = _gmail_mime("send_message", from_addr="reports@example.com")
    raw = [k for k in mime.keys()]
    assert "To" in raw and "Subject" in raw and "From" in raw
    assert "to" not in raw and "subject" not in raw


@pytest.mark.parametrize("casing", [
    ("Subject", "To", "From", "Date"),      # canonical — most senders
    ("subject", "to", "from", "date"),      # what this provider used to write
    ("SUBJECT", "TO", "FROM", "DATE"),      # legal, and someone will
])
def test_headers_are_read_case_insensitively(casing):
    """The fix that actually holds: a correspondent may use any casing, so
    reading must not depend on it."""
    from core.providers.mail.gmail_provider import GmailProvider

    subj, to, frm, date = casing
    svc = MagicMock()
    svc.users().messages().get().execute.return_value = {
        "id": "m1",
        "payload": {"headers": [
            {"name": subj, "value": "Weekly Report"},
            {"name": to, "value": "a@b.com, c@d.com"},
            {"name": frm, "value": "sender@x.com"},
            {"name": date, "value": "Tue, 11 Aug 2026 18:12:50 -0700"},
        ]},
    }
    m = GmailProvider(service=svc).get_message("m1")
    assert m.subject == "Weekly Report"
    assert m.to == ["a@b.com", "c@d.com"]
    assert m.from_ == "sender@x.com"
    assert m.date == "Tue, 11 Aug 2026 18:12:50 -0700"
