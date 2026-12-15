"""A message with a From carries Reply-To = that From, on both backends.

2026-12-08: the platform sends from the delegated mailbox with
``From: operations@`` (a send-as alias of that mailbox). The operator replied
to one and Gmail addressed the reply to their personal address: a reply from
the mailbox that OWNS the From alias is treated as a reply to its own sent
mail, so it goes to the original recipients. Nothing in the message said
otherwise — no sender set Reply-To. The builders now set it whenever a From
is given; for any other recipient that changes nothing, since a reply already
went to From.

Gmail is checked on the RFC 5322 bytes the API receives. Graph is checked on
the REAL msgraph model classes (installed here), not stand-ins — fakes written
to match the code hid four Graph defects (CLAUDE.md, *Microsoft Graph*).
"""
from __future__ import annotations

import base64
import email
from types import SimpleNamespace

import pytest

from core.providers.mail.gmail_provider import GmailProvider

FROM = "Operations Team <operations@example.com>"


def _gmail():
    captured = {}

    class _Ep:
        def create(self, userId, body):
            captured["body"] = body
            return SimpleNamespace(execute=lambda: {"id": "x1", "threadId": "t1",
                                                    "message": {"id": "m1", "threadId": "t1"}})

        send = create

    svc = SimpleNamespace(users=lambda: SimpleNamespace(drafts=lambda: _Ep(), messages=lambda: _Ep()))
    gp = GmailProvider.__new__(GmailProvider)
    gp._get_service = lambda: svc
    return gp, captured


def _sent(captured):
    body = captured["body"]
    raw = body["message"]["raw"] if "message" in body else body["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))


@pytest.mark.parametrize("method", ["create_draft", "send_external"])
def test_gmail_reply_to_is_the_from(method):
    gp, cap = _gmail()
    getattr(gp, method)(to=["vendor@example.org"], subject="s", body="b", from_addr=FROM)
    msg = _sent(cap)
    assert msg["From"] == FROM
    assert msg["Reply-To"] == FROM


def test_gmail_no_from_means_no_reply_to():
    """Without a From the message is from the mailbox itself; inventing a
    Reply-To there would point replies somewhere nobody chose."""
    gp, cap = _gmail()
    gp.create_draft(to=["vendor@example.org"], subject="s", body="b")
    assert _sent(cap)["Reply-To"] is None


def test_graph_reply_to_is_the_from_on_the_real_sdk():
    pytest.importorskip("msgraph.generated.models.message")
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    m = MicrosoftProvider._build_message(["vendor@example.org"], "s", "b", from_addr=FROM)
    assert len(m.reply_to) == 1
    addr = m.reply_to[0].email_address
    assert (addr.address, addr.name) == ("operations@example.com", "Operations Team")


def test_graph_no_from_means_no_reply_to():
    pytest.importorskip("msgraph.generated.models.message")
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    m = MicrosoftProvider._build_message(["vendor@example.org"], "s", "b")
    assert not m.reply_to
