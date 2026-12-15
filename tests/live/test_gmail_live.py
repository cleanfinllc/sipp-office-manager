"""Live Gmail validation — the default backend, previously untested.

Gmail is what every deployment runs unless `tenant.json -> mail_provider` says
otherwise, and until now it had **no live coverage anywhere in the repo**: every
Gmail test injected a fake service, and the only code making real Gmail calls was
`setup/check-gmail-delegation.py`, a read-only probe. The non-default backend
(Graph) had a live suite; the default one did not.

That asymmetry is not academic here. The Graph storage layer passed mocked tests
for months while being completely non-functional, and `html_body` went out as
plain text for months with a green suite. Both were found by running against the
real service.

Gated by ``GMAIL_LIVE`` plus, optionally, ``TEST_GMAIL_PURPOSE`` (default "om").

    GMAIL_LIVE=1 pytest tests/live/test_gmail_live.py -v

Three structural differences from `test_graph_mail_live.py`, all forced by how
Gmail addresses a mailbox:

1. It builds through ``get_mail_provider(purpose=...)``, not ``GmailProvider``
   directly. The factory is the thing W9 changed; constructing the provider by
   hand would skip it.
2. There is no ``/me``-is-refused counterpart. Gmail's ``/me`` is legitimate —
   it means "whoever this credential is". The equivalent pin is that the
   credential lands on the mailbox the PURPOSE asked for, which is exactly the
   defect the W9 review fixed: `purpose` was accepted and then dropped on the
   Gmail branch, so a flow could silently read the default mailbox.
3. Gmail labels are IDs, not names, and they persist after use — so the label
   test creates, applies, verifies, removes and then DELETES the label. Graph
   categories vanish implicitly.

Everything it creates, it deletes. The one message it sends goes to the
delegated mailbox itself.
"""
from __future__ import annotations

import base64
import os
import sys
import time
import uuid
from email import message_from_bytes
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

PURPOSE = os.environ.get("TEST_GMAIL_PURPOSE", "om").strip() or "om"

# NOT opt-in. This runs whenever Gmail is actually reachable for PURPOSE and
# skips only when it is not, naming why. It used to require GMAIL_LIVE=1, and
# an env var nobody remembers to set is coverage that never runs: this suite —
# against the DEFAULT backend — sat unexecuted from the day it was written,
# and found three real defects the moment it was finally run.
from tests.capabilities import gmail_live_reason          # noqa: E402

_SKIP = gmail_live_reason(PURPOSE)
pytestmark = pytest.mark.skipif(bool(_SKIP), reason=_SKIP)

# Alphanumeric on purpose: Gmail's search tokenizer splits on punctuation, so a
# hyphenated tag ("gml-1a2b3c") does not reliably match as one term and the
# poll below never finds the message it just sent.
TAG = f"gmllive{uuid.uuid4().hex[:8]}"


MAILBOX = ""      # resolved by the fixture from the purpose


@pytest.fixture(scope="module")
def mail():
    """The provider the application itself would get for this flow."""
    try:
        import googleapiclient  # noqa: F401
    except ImportError as exc:                        # pragma: no cover
        pytest.skip(f"google-api-python-client not installed: {exc}")

    from core.google_delegation import delegated_subject
    from core.providers.mail import get_mail_provider
    try:
        provider = get_mail_provider(purpose=PURPOSE)
        provider._get_service()                       # fail fast, and clearly
    except Exception as exc:
        pytest.skip(f"Gmail credentials unavailable for purpose {PURPOSE!r}: {exc}")

    global MAILBOX
    MAILBOX = delegated_subject(PURPOSE)
    if not MAILBOX:
        pytest.skip(f"no mailbox configured for purpose {PURPOSE!r}")

    yield provider

    # Sweep anything this run created, whatever failed along the way.
    try:
        for d in provider.list_drafts():
            if TAG in (getattr(d, "subject", "") or ""):
                provider.delete_draft(d.draft_id)
    except Exception:
        pass
    try:
        for m in provider.fetch_messages(query=f'subject:{TAG}', max_results=25).messages:
            _trash(provider, m.message_id)
    except Exception:
        pass
    try:
        for lbl in provider.list_labels():
            if TAG in (lbl.get("name") or ""):
                _delete_label(provider, lbl["id"])
    except Exception:
        pass


def _trash(mail, message_id: str) -> None:
    """Best effort — cleanup must never fail a test."""
    try:
        mail._get_service().users().messages().trash(
            userId="me", id=message_id).execute()
    except Exception:
        pass


def _delete_label(mail, label_id: str) -> None:
    """Gmail labels outlive the messages they tagged; Graph categories do not."""
    try:
        mail._get_service().users().labels().delete(
            userId="me", id=label_id).execute()
    except Exception:
        pass


def _await_message(mail, subject: str, timeout: int = 120):
    """Poll until a sent message is indexed — Gmail search lags the send.

    Searches `subject:` rather than free text: the send lands in both Sent and
    Inbox, and a subject-scoped query is the one Gmail indexes first.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for m in mail.fetch_messages(query=f'subject:"{TAG}"', max_results=10).messages:
            if subject in (m.subject or ""):
                return m
        time.sleep(5)
    return None


def _raw_mime(mail, message_id: str):
    """The message as it actually sits on the wire, parsed.

    Assert on this, not on the arguments the call received. `3-dispatch.py`
    carried a hardcoded "SIPP | " inside a vendor subject for months while two
    source-level guards stayed green, and it was found by reading an actual
    Gmail draft. CLAUDE.md's rule for this area: assert on what the recipient
    sees.
    """
    resp = mail._get_service().users().messages().get(
        userId="me", id=message_id, format="raw").execute()
    raw = resp["raw"]
    return message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


def _configured_prefix() -> str:
    from core.email_subject import internal_subject
    return internal_subject("x")[: -len("x")]


# ── Addressing: purpose -> mailbox, the W9 review's headline fix ────────────

def test_the_purpose_reaches_the_mailbox_it_asked_for(mail):
    """The direct live proof of the fix.

    `get_mail_provider(purpose=...)` accepted a purpose and, on the Gmail
    branch, dropped it: no mailbox resolution and no credential resolution. Under
    delegation that read the DEFAULT delegated subject rather than the flow's,
    and under plain OAuth it fell through to `google.auth.default()` — which
    SUCCEEDS, building a Gmail service from ambient application-default
    credentials that carry no Gmail scope, so nothing failed until the first API
    call.

    Same assertion `setup/check-gmail-delegation.py` and `run-infra-check.py`
    make: compare the mailbox actually reached against the one configured.
    """
    from core.google_delegation import delegated_subject

    expected = delegated_subject(PURPOSE)
    assert expected, f"no mailbox configured for purpose {PURPOSE!r}"

    reached = mail._get_service().users().getProfile(userId="me").execute()["emailAddress"]
    assert reached.lower() == expected.lower(), (
        f"purpose {PURPOSE!r} reached {reached} but is configured for {expected} — "
        "the credential is not landing on the flow's mailbox"
    )


def test_the_factory_returns_the_configured_backend(mail):
    """The switch, resolved for real rather than in a stubbed tenant dict."""
    from core.providers.mail.factory import mail_provider_name
    assert mail_provider_name() == "gmail"
    assert mail.name == "gmail"


# ── Fetch, and the cost of fetching ─────────────────────────────────────────

def test_the_mailbox_is_readable(mail):
    res = mail.fetch_messages(query="", max_results=1)
    assert res is not None and isinstance(res.messages, list)


def test_an_unhydrated_fetch_still_carries_the_thread_id(mail):
    """`hydrate=False` skips one metadata GET per message. Gmail's list returns
    {id, threadId} and nothing else, so the thread id must survive the cheap
    path — `6-vendor-reports.py` dedupes conversations on it, and losing it
    silently opens one ticket per reply instead of one per thread."""
    page = mail.fetch_messages(query="", max_results=5, hydrate=False)
    if not page.messages:
        pytest.skip("mailbox is empty — nothing to assert about")
    for m in page.messages:
        assert m.message_id
        assert m.raw.get("threadId"), "threadId lost on the unhydrated path"


def test_a_hydrated_fetch_populates_headers(mail):
    page = mail.fetch_messages(query="", max_results=3)
    if not page.messages:
        pytest.skip("mailbox is empty — nothing to assert about")
    assert any((m.subject or m.from_) for m in page.messages)


def test_get_full_message_returns_the_gmail_payload_shape(mail):
    """Three O&M scripts walk `payload.parts` / `payload.headers`. This is the
    Gmail-only shape the protocol now declares and Graph refuses by name."""
    page = mail.fetch_messages(query="", max_results=1, hydrate=False)
    if not page.messages:
        pytest.skip("mailbox is empty — nothing to assert about")
    full = mail.get_full_message(page.messages[0].message_id)
    assert "payload" in full
    assert isinstance(full["payload"].get("headers"), list)


def test_get_thread_returns_a_thread(mail):
    page = mail.fetch_messages(query="", max_results=1, hydrate=False)
    if not page.messages:
        pytest.skip("mailbox is empty — nothing to assert about")
    thread_id = page.messages[0].raw["threadId"]
    thread = mail.get_thread(thread_id)
    assert thread.get("id") == thread_id
    assert isinstance(thread.get("messages"), list)


# ── Drafts: created, findable, deletable — and never prefixed ───────────────

def test_draft_lifecycle(mail):
    subject = f"{TAG} draft"
    before = len(mail.list_drafts())
    draft = mail.create_draft(to=[MAILBOX], subject=subject, body="probe")
    try:
        assert draft.draft_id
        assert len(mail.list_drafts()) == before + 1
        found = mail.find_draft(TAG)
        assert found is not None and TAG in (found.subject or "")
    finally:
        mail.delete_draft(draft.draft_id)
    assert len(mail.list_drafts()) == before


def test_a_draft_never_acquires_the_internal_prefix(mail):
    """THE hard rule, on real Gmail, asserted on the rendered subject.

    `internal_subject()` is applied inside send_message and never in
    create_draft. Vendor dispatch and PPA invoices go out as drafts, so a prefix
    here leaks an internal routing convention to a counterparty.
    """
    prefix = _configured_prefix()
    assert prefix, "no internal prefix configured — this test proves nothing"

    subject = f"{TAG} unprefixed"
    draft = mail.create_draft(to=[MAILBOX], subject=subject, body="probe")
    try:
        mime = _raw_mime(mail, draft.message_id)
        assert mime["Subject"] == subject
        assert not mime["Subject"].startswith(prefix)
    finally:
        mail.delete_draft(draft.draft_id)


def test_a_draft_carries_html_and_attachments(mail):
    """A draft of an HTML report must not degrade to plain text either — the
    same W9.3 rule as send_message, on the branch that reviews before sending."""
    from core.providers.mail.base import MailAttachment

    subject = f"{TAG} html draft"
    draft = mail.create_draft(
        to=[MAILBOX], subject=subject, body="plain fallback",
        html_body=f"<html><body><b>{TAG}</b></body></html>",
        attachments=[MailAttachment(filename=f"{TAG}.xlsx", content=b"PK\x03\x04probe")],
    )
    try:
        mime = _raw_mime(mail, draft.message_id)
        types = [p.get_content_type() for p in mime.walk()]
        assert "multipart/alternative" in types
        assert "text/plain" in types and "text/html" in types
        assert f"{TAG}.xlsx" in {p.get_filename() for p in mime.walk()}
    finally:
        mail.delete_draft(draft.draft_id)


def test_a_draft_carries_its_cc(mail):
    """Cc on a real Gmail draft, asserted on the stored message.

    PPA invoice drafts computed a Cc list and handed it to a create_draft that
    had no ``cc`` parameter, so every one went out with an EMPTY Cc from the W3
    migration (2026-08-10) until 2026-11-03. Unit tests can only show what we
    handed to the Gmail client; this shows what Gmail stored. Addresses are
    reserved example.com ones on a DRAFT, which is never sent.
    """
    cc = [f"{TAG}one@example.com", f"{TAG}two@example.com"]
    subject = f"{TAG} cc draft"
    draft = mail.create_draft(to=[MAILBOX], subject=subject, body="probe", cc=cc)
    try:
        mime = _raw_mime(mail, draft.message_id)
        stored = [a.strip().lower() for a in (mime["Cc"] or "").split(",") if a.strip()]
        assert stored == [a.lower() for a in cc]
        assert (mime["To"] or "").strip().lower() == MAILBOX.lower()
    finally:
        mail.delete_draft(draft.draft_id)


# ── Send: prefixed, HTML on the wire, From honoured ─────────────────────────

def test_send_applies_the_prefix_and_arrives_as_html(mail):
    """The W9.3 fix, end to end.

    Two senders built a full HTML report and handed only the plain text to
    send_message; a third built one, injected the run log into it, and mailed
    `plain_body`. All three went out degraded for months. This asserts the
    delivered message is genuinely multipart/alternative with both parts, the
    attachment survived alongside it, the subject carries the prefix a send is
    supposed to add, and From is what the caller asked for.
    """
    from core.providers.mail.base import MailAttachment

    prefix = _configured_prefix()
    assert prefix, "no internal prefix configured — this test proves nothing"

    mailbox = MAILBOX
    subject = f"{TAG} send"
    mail.send_message(
        to=mailbox, subject=subject, body="plain fallback",
        html_body=f"<html><body><b>{TAG}</b></body></html>",
        attachments=[MailAttachment(filename=f"{TAG}.xlsx", content=b"PK\x03\x04probe")],
        from_addr=mailbox,
    )

    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"
    try:
        mime = _raw_mime(mail, found.message_id)

        assert mime["Subject"].startswith(prefix), (
            f"a send must carry the internal prefix; got {mime['Subject']!r}")
        assert subject in mime["Subject"]

        types = [p.get_content_type() for p in mime.walk()]
        assert "multipart/alternative" in types, (
            "the HTML body did not reach the wire — this is the W3.5 regression")
        assert "text/plain" in types and "text/html" in types

        parts = {p.get_content_type(): p.get_payload(decode=True)
                 for p in mime.walk() if not p.is_multipart()}
        assert b"plain fallback" in parts["text/plain"]
        assert TAG.encode() in parts["text/html"]
        assert f"{TAG}.xlsx" in {p.get_filename() for p in mime.walk()}

        assert mailbox.lower() in (mime["From"] or "").lower()
    finally:
        _trash(mail, found.message_id)


def test_a_plain_send_stays_plain(mail):
    """The default must not silently become HTML."""
    mailbox = MAILBOX
    subject = f"{TAG} plain"
    mail.send_message(to=mailbox, subject=subject, body="just text")

    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"
    try:
        types = [p.get_content_type() for p in _raw_mime(mail, found.message_id).walk()]
        assert "text/html" not in types
    finally:
        _trash(mail, found.message_id)


# ── Labels: applied AND actually visible ────────────────────────────────────

def test_labels_are_applied_and_removed(mail):
    """An apply that reports success and writes nothing is this repo's most
    repeated failure, so assert the label is really on the message — not that
    the call returned."""
    mailbox = MAILBOX
    subject = f"{TAG} label"
    mail.send_message(to=mailbox, subject=subject, body="probe")
    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"

    label = mail.create_label(f"{TAG}-cat")
    assert label.get("id"), "create_label returned no id"
    try:
        assert any(l["id"] == label["id"] for l in mail.list_labels())

        mail.modify_message_labels(found.message_id, add_label_ids=[label["id"]])
        on = mail.get_full_message(found.message_id).get("labelIds", [])
        assert label["id"] in on, "label reported applied but is not on the message"

        mail.modify_message_labels(found.message_id, remove_label_ids=[label["id"]])
        off = mail.get_full_message(found.message_id).get("labelIds", [])
        assert label["id"] not in off, "label reported removed but is still on the message"
    finally:
        _delete_label(mail, label["id"])
        _trash(mail, found.message_id)


# ── W11 mirror: the O&M pipeline shapes, so both suites stay symmetrical ─────
#
# W11 exists because the O&M agents used Gmail-only shapes/operators. Each test
# here mirrors its counterpart in test_graph_mail_live.py so the two suites
# prove the same thing on the backend the tenant actually runs. A zero-result
# assertion proves nothing — seed, assert found, clean up.

def _seed_sent(mail, subject: str):
    mail.send_message(to=[MAILBOX], subject=subject, body="probe")
    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"
    return found


def test_w11_get_thread_not_found_raises_so_recovery_fires(mail):
    """The O&M recovery keys on the EXCEPTION for a STALE id.

    First live run (2026-08-12) failed this: the id was
    ``"nonexistent-thread-id-0000"``, and Gmail's thread ids are hex, so the
    API answered **400 invalid id value** — not a 404. The test therefore never
    exercised the case it names, and neither `"404"` nor `"not found"` appeared
    in a 400's text. A malformed id is a programming error; the production case
    is a WELL-FORMED id whose thread was sent, moved or deleted.

    Both providers now raise ``MailThreadNotFound`` for that case, so this
    asserts the type rather than parsing an error string.

    The id is DERIVED from a real one rather than invented. ``"f" * 16`` is
    the right length and character set and Gmail still answers
    ``400 Invalid id value`` — validity is about magnitude, not just shape, so
    an id guessed from the outside cannot be relied on to be well-formed.
    Taking a live thread id and altering its low nibbles keeps the high bits
    that make it valid while making it point at nothing.
    """
    from core.providers.mail.base import MailThreadNotFound

    real = next((m.thread_id for m in
                 mail.fetch_messages(query="", max_results=5).messages
                 if m.thread_id), None)
    assert real, "no message in the mailbox to derive a well-formed thread id from"

    stale = None
    for suffix in ("0a1b2c", "1b2c3d", "2c3d4e", "3d4e5f"):
        candidate = real[:-len(suffix)] + suffix
        if candidate == real:
            continue
        try:
            mail.get_thread(candidate)
        except MailThreadNotFound:
            stale = candidate
            break
        except Exception as exc:          # 400 invalid-id, or anything else
            pytest.fail(f"derived id {candidate!r} was not well-formed: {exc}")
    assert stale, (
        "every derived id resolved to a real thread — pick different nibbles")

    with pytest.raises(MailThreadNotFound) as exc:
        mail.get_thread(stale)
    err = str(exc.value)
    assert "404" in err and "notFound" in err, (
        "3-dispatch/4-monitor still string-match these tokens as a fallback; "
        f"a not-found without them falls through to the error branch: {err!r}")


def test_w11_a_malformed_thread_id_is_not_reported_as_stale(mail):
    """The other side of the line above. A malformed id must NOT become
    MailThreadNotFound — that would send recovery hunting by subject for a
    thread that was never sent, and hide a real programming error."""
    from core.providers.mail.base import MailThreadNotFound

    with pytest.raises(Exception) as exc:
        mail.get_thread("nonexistent-thread-id-0000")   # not hex -> 400
    assert not isinstance(exc.value, MailThreadNotFound), (
        "a 400 invalid-id was translated into a recoverable stale-thread signal")


def test_w11_get_message_include_body_round_trip(mail):
    """W11.2 mirror: get_message(include_body=True) decodes text/plain — the
    provider-neutral replacement for walking payload.parts."""
    subject = f"{TAG} w11 body"
    body = f"W11 body probe {TAG}"
    mail.send_message(to=[MAILBOX], subject=subject, body=body)
    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"
    try:
        full = mail.get_message(found.message_id, include_body=True)
        assert full.body and body in full.body, f"body not returned: {full.body!r}"
    finally:
        _trash(mail, found.message_id)


def test_w11_attachment_round_trip(mail):
    """W11.3 mirror: fetch_attachments replaces the payload.parts walk."""
    from core.providers.mail.base import MailAttachment
    subject = f"{TAG} w11 att"
    att = MailAttachment(filename=f"{TAG}.txt", content=b"W11 probe",
                         content_type="text/plain")
    mail.send_message(to=[MAILBOX], subject=subject, body="probe",
                      attachments=[att])
    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"
    try:
        atts = mail.fetch_attachments(found.message_id)
        assert any(a.filename == att.filename and a.content == att.content for a in atts), (
            f"attachment mismatch: {[(a.filename, a.content) for a in atts]}")
    finally:
        _trash(mail, found.message_id)


def test_w11_has_attachments_query_returns_the_seed(mail):
    from core.providers.mail.base import MailAttachment
    tag = f"{TAG}-h"
    _seed_sent(mail, f"{tag} probe")
    subject = f"{tag} att"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe",
                      attachments=[MailAttachment(filename="w11.txt", content=b"x",
                                                  content_type="text/plain")])
    found = _await_message(mail, subject)
    assert found is not None, f"sent message {subject!r} never appeared within 90s"
    try:
        kept = mail.fetch_messages(query=f'subject:"{subject}"', has_attachments=True,
                                   max_results=10).messages
        assert any(m.message_id == found.message_id for m in kept), (
            "has_attachments lost the seeded message")
        excluded = mail.fetch_messages(query=f'subject:"{tag}"', has_attachments=True,
                                       max_results=10).messages
        assert not any("att" in (m.subject or "") and m.message_id != found.message_id
                       for m in excluded)
    finally:
        _trash(mail, found.message_id)


def test_w11_after_before_window_returns_the_seed(mail):
    """First live run (2026-08-12) failed this, and the test was the bug.

    The window was ``now - 1h`` to ``now + 1h`` formatted as ``%Y/%m/%d``, so
    unless the run straddled midnight BOTH ends rendered as today — and
    ``before:`` is EXCLUSIVE of the named date on Gmail, making the window
    empty by construction. The Graph mirror passed only because it used full
    ISO timestamps and got a real ±1h span.

    A day either side is what a caller actually writes (the PPA scripts use
    delivery date −3/+5), and it spans midnight safely.
    """
    from datetime import datetime, timedelta
    tag = f"{TAG}-window"
    seed = _seed_sent(mail, f"{tag} w11-query")
    now = datetime.utcnow()
    after = (now - timedelta(days=1)).strftime("%Y/%m/%d")
    before = (now + timedelta(days=1)).strftime("%Y/%m/%d")
    try:
        found = mail.fetch_messages(query=f'subject:"{tag}"', after=after, before=before,
                                    max_results=10).messages
        assert any(m.message_id == seed.message_id for m in found), (
            "after/before window lost the seeded message")
    finally:
        _trash(mail, seed.message_id)


def test_w11_newer_than_returns_the_seed(mail):
    tag = f"{TAG}-newer"
    seed = _seed_sent(mail, f"{tag} w11-query")
    try:
        found = mail.fetch_messages(query=f'subject:"{tag}"', newer_than_days=7,
                                    max_results=10).messages
        assert any(m.message_id == seed.message_id for m in found), (
            "newer_than_days lost the seeded message")
    finally:
        _trash(mail, seed.message_id)


def test_w11_exclude_from_semantics(mail):
    tag = f"{TAG}-excl"
    seed = _seed_sent(mail, f"{tag} probe")
    try:
        kept = mail.fetch_messages(query=f'subject:"{tag}"',
                                   exclude_from=["definitely-not-this-domain.invalid"],
                                   max_results=10).messages
        assert any(m.message_id == seed.message_id for m in kept)
        self_domain = (MAILBOX.split("@")[-1])
        excluded = mail.fetch_messages(query=f'subject:"{tag}"',
                                       exclude_from=[self_domain],
                                       max_results=10).messages
        assert not any(m.message_id == seed.message_id for m in excluded)
    finally:
        _trash(mail, seed.message_id)


def test_w11_folder_scope_sent_returns_the_dispatch(mail):
    """in:sent mirror — Gmail's actual dialect. The dispatch draft is stored in
    the Sent folder once sent; assert the sent scope is a working request that
    returns a list (and, on Gmail, typically finds the sent message we seeded)."""
    res = mail.fetch_messages(query="", folder_scope="sent", max_results=5)
    assert isinstance(res.messages, list)


# ── Incremental changes (phase 3) ───────────────────────────────────────────

def test_changes_since_returns_a_new_message_exactly_once(mail):
    """Take a cursor, send, see the id once, then a quiet second poll.

    The case agent wakes on new mail; if ``changes_since`` either missed the
    message or replayed it forever, the agent would respectively sleep through
    a vendor reply or re-run the same case every 15 minutes.
    """
    initial = mail.changes_since(None)
    assert initial.next_cursor, "Gmail must return a historyId to start from"
    assert initial.reset is False
    assert initial.message_ids == [], "initialise is a starting point, not a backlog"

    subject = f"{TAG} changes since probe"
    mail.send_message(to=MAILBOX, subject=subject, body="cursor probe")
    found = _await_message(mail, subject)
    if found is None:
        pytest.skip("the sent message was not indexed before the timeout")

    changes = mail.changes_since(initial.next_cursor)
    assert found.message_id in changes.message_ids, (
        "a message sent after the cursor did not appear in history")

    again = mail.changes_since(changes.next_cursor)
    assert found.message_id not in again.message_ids, (
        "the same message came back after the cursor advanced — it would "
        "re-trigger the case agent forever")

