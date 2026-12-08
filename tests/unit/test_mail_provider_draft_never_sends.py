"""Structural guard: vendor drafts are never prefixed and never sent.

Backlog W3 hard rules:
  1. Vendor emails are DRAFTS, never sends. Only the admin address receives a
     `send`.
  2. `internal_subject()` is applied inside `send_message` (GmailProvider) and
     NEVER in `create_draft` — the structural branch-point that makes rule 1
     enforceable rather than a convention each call site remembers.

This test proves rule 2 stays structural on the migrated provider: a draft
created through GmailProvider must carry the caller's subject verbatim, while
send_message must apply the configured prefix (idempotently, like the legacy
EmailClient).

The legacy test `test_internal_subject_prefix.py` keeps covering the legacy
core/providers/email/ clients independently — it must stay passing unmodified
throughout the migration.
"""
from __future__ import annotations

import re

import pytest

from core.providers.mail.base import MailAttachment, MailDraft
from core.providers.mail.gmail_provider import GmailProvider


class _Req:
    """A googleapiclient request-like: carrying a result, resolved by .execute()."""

    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class _FakeMessages:
    """Minimal Gmail message stub capturing send/create payloads."""

    def __init__(self):
        self.sent: list[dict] = []
        self.drafts: list[dict] = []

    def send(self, userId="me", body=None):
        self.sent.append(body)
        return _Req({"id": f"sent-{len(self.sent)}"})

    def modify(self, userId="me", id=None, body=None):
        return _Req({"id": id})


class _FakeDrafts:
    def __init__(self, messages):
        self._messages = messages

    def create(self, userId="me", body=None):
        self._messages.drafts.append(body)
        return _Req({
            "id": f"draft-{len(self._messages.drafts)}",
            "message": {"id": "m1"},
        })


class _FakeUsers:
    def __init__(self):
        self._messages = _FakeMessages()
        self._drafts = _FakeDrafts(self._messages)

    def messages(self):
        return self._messages

    def drafts(self):
        return self._drafts


class _FakeService:
    def __init__(self):
        self._users = _FakeUsers()

    def users(self):
        return self._users

    def close(self):
        pass


def _decode_raw(raw: str) -> str:
    import base64
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad).decode("utf-8", "replace")


def _subject_of(mime_bytes: bytes) -> str:
    text = mime_bytes.decode("utf-8", "replace")
    m = re.search(r"^subject:\s*(.+)$", text, re.MULTILINE | re.IGNORECASE)
    return m.group(1).strip() if m else ""


@pytest.fixture
def provider():
    svc = _FakeService()
    p = GmailProvider(service=svc)
    return p, svc


@pytest.fixture()
def admin_allowlist(monkeypatch):
    """S4: pin the send allowlist so unit tests don't depend on config."""
    monkeypatch.setenv("SIPP_MAIL_ALLOWLIST", "admin@example.com")


def test_send_message_applies_internal_subject_prefix(provider, monkeypatch, admin_allowlist):
    p, svc = provider
    # Pin the prefix to a known value (config may not be loaded in tests).
    # send_message imports `internal_subject` locally from core.email_subject,
    # so that module's binding is the monkeypatch target.
    monkeypatch.setattr(
        "core.email_subject.internal_subject",
        lambda subject: f"SIPP - {subject}" if not subject.startswith("SIPP - ") else subject,
    )
    p.send_message("admin@example.com", "Daily Report", "body")
    raw = svc._users._messages.sent[0]["raw"]
    assert _subject_of(_decode_raw(raw).encode()) == "SIPP - Daily Report"


def test_send_message_to_non_allowlisted_address_raises(provider, admin_allowlist):
    """S4: `send` is internal-only — any recipient outside the allowlist is refused."""
    p, svc = provider
    with pytest.raises(ValueError, match="non-admin recipient"):
        p.send_message("vendor@example.com", "Hi", "body")
    # Structural proof: nothing was ever sent.
    assert svc._users._messages.sent == []


def test_send_message_accepts_allowlisted_admin(provider, monkeypatch, admin_allowlist):
    """S4: an allowlisted admin address sends normally (prefix still applied)."""
    p, svc = provider
    monkeypatch.setattr(
        "core.email_subject.internal_subject",
        lambda subject: f"SIPP - {subject}" if not subject.startswith("SIPP - ") else subject,
    )
    p.send_message("ADMIN@EXAMPLE.COM", "Daily Report", "body")
    assert len(svc._users._messages.sent) == 1


def test_create_draft_never_applies_prefix(provider):
    """A vendor draft must carry the caller's subject verbatim."""
    p, svc = provider
    draft = p.create_draft("vendor@example.com", "Vendor Invoice 123", "please review")
    assert isinstance(draft, MailDraft)
    assert draft.draft_id == "draft-1"
    assert draft.subject == "Vendor Invoice 123"
    raw_body = svc._users._messages.drafts[0]["message"]["raw"]
    assert _subject_of(_decode_raw(raw_body).encode()) == "Vendor Invoice 123"
    # Structural proof: no send was ever issued.
    assert svc._users._messages.sent == []


def test_create_draft_to_vendor_address_still_works(provider):
    """S4: drafts stay unrestricted — vendor drafts are the human-review path."""
    p, svc = provider
    draft = p.create_draft("any-vendor@external.com", "Invoice 789", "please review")
    assert isinstance(draft, MailDraft)
    assert svc._users._messages.sent == []


def test_create_draft_supports_attachments(provider):
    p, svc = provider
    att = MailAttachment(filename="invoice.pdf", content=b"%PDF-1.4 abc")
    draft = p.create_draft("vendor@example.com", "Inv 456", "see att", attachments=[att])
    assert draft.draft_id == "draft-1"
    text = _decode_raw(svc._users._messages.drafts[0]["message"]["raw"])
    assert "invoice.pdf" in text

# ── The subject a vendor actually receives ──────────────────────────────────
#
# Rule 2 above is about the transport: create_draft never applies
# internal_subject(). That is necessary and was not sufficient. A caller can
# still hardcode a prefix into the subject string it hands to create_draft, and
# one did: `3-dispatch.py` built "SIPP | O&M Dispatch — …" as a literal, so
# every real vendor dispatch draft carried the internal convention while both
# guards stayed green.
#
# The retired `test_vendor_dispatch_subject_is_left_alone` asserted only that
# the vendor subject line did not *call* `internal_subject()` — a property the
# literal satisfied perfectly. It passed on both sides of the defect. The
# literal was found on 2026-08-11 by reading an actual draft in Gmail.
#
# These assert the rendered string instead.

import importlib.util  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]
_DISPATCH = _ROOT / "modules" / "om-manager" / "scripts" / "3-dispatch.py"


@pytest.fixture(scope="module")
def dispatch():
    sys.path.insert(0, str(_ROOT))
    spec = importlib.util.spec_from_file_location("_om_dispatch", _DISPATCH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_om_dispatch"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_vendor_subject_carries_no_internal_prefix(dispatch):
    from core.email_subject import internal_subject

    subject = dispatch.vendor_dispatch_subject(
        "", "City of Riverton - Records Hall", "SMA CORE-1 62kW - Inv 1",
        "Rule Tool Alert", "2026-06-18", "TKT-00154")

    configured = internal_subject("x")[: -len("x")]      # e.g. "SIPP - "
    assert configured and configured not in subject
    assert "SIPP" not in subject, (
        f"a vendor is about to receive {subject!r} — no internal convention "
        "may leak into vendor-facing mail"
    )
    assert subject.startswith("O&M Dispatch — ")


def test_vendor_subject_still_carries_the_test_mode_marker(dispatch):
    """`prefix` is the run-mode marker, not the routing prefix — a test-mode
    draft must still be obviously a test."""
    subject = dispatch.vendor_dispatch_subject(
        "[TEST] ", "Site", "Inv 1", "Fault", "2026-06-18", "TKT-00001")
    assert subject.startswith("[TEST] O&M Dispatch — ")


def test_vendor_subject_identifies_the_ticket_and_site(dispatch):
    subject = dispatch.vendor_dispatch_subject(
        "", "Pine Hollow", "3 units", "Comms Loss", "2026-08-01", "TKT-00152")
    for part in ("Pine Hollow", "3 units", "Comms Loss", "2026-08-01", "TKT-00152"):
        assert part in subject


def test_no_source_file_hardcodes_the_legacy_pipe_prefix():
    """The ad-hoc 'SIPP | ' convention predates internal_subject(). CLAUDE.md
    already claimed these were gone; one survived in the one file the scan
    deliberately skipped, because it builds both vendor and admin subjects."""
    import re as _re
    offenders = []
    for path in _ROOT.rglob("*.py"):
        if any(p in path.parts for p in (".git", "node_modules", "__pycache__", "tests")):
            continue
        src = path.read_text(encoding="utf-8", errors="replace")
        code = _re.sub(r'("""|\'\'\')(?:.|\n)*?\1', "", src)   # drop docstrings
        code = _re.sub(r"#.*", "", code)                        # drop comments
        if "SIPP | " in code:
            offenders.append(str(path.relative_to(_ROOT)))
    assert not offenders, f"hardcoded 'SIPP | ' in: {offenders}"
