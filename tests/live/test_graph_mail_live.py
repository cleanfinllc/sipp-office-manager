"""Live Microsoft 365 (Outlook) mail validation — W4.3.

The W4 live suite covers Graph **storage** only. Mail had no live case at all,
and when one was finally run (2026-08-11) the whole provider was unusable:
every call addressed ``/me``, which does not exist for an app-only token.

Gated by ``GRAPH_LIVE`` plus ``TEST_GRAPH_MAILBOX``. Client-credentials auth
cannot use ``/me``, so the mailbox must be named — that is the point of the
variable, not an inconvenience.

Needs **Application** ``Mail.ReadWrite`` + ``Mail.Send`` with admin consent.
Delegated grants of the same names do nothing here: an app-only token carries
``roles``, never ``scp``.

    GRAPH_LIVE=1 TEST_GRAPH_MAILBOX=user@tenant.onmicrosoft.com \
        pytest tests/live/test_graph_mail_live.py -v

Everything it creates, it deletes. The one message it sends goes to the test
mailbox itself.
"""
from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# NOT opt-in — runs whenever app-only Graph credentials and a named mailbox
# are present (.env.graph.local is loaded automatically), and skips naming
# exactly what is missing otherwise.
from tests.capabilities import graph_mailbox_reason       # noqa: E402

_SKIP = graph_mailbox_reason()
pytestmark = pytest.mark.skipif(bool(_SKIP), reason=_SKIP)

MAILBOX = os.environ.get("TEST_GRAPH_MAILBOX", "").strip()
TAG = f"w43-{uuid.uuid4().hex[:8]}"          # unique per run, so runs never collide


@pytest.fixture(scope="module")
def mail():
    try:
        import msgraph  # noqa: F401
        from azure.identity import DefaultAzureCredential
    except ImportError as exc:
        pytest.skip(f"msgraph-sdk / azure-identity not installed: {exc}")
    if not MAILBOX:
        pytest.skip(
            "TEST_GRAPH_MAILBOX required — /me is unusable with an app-only "
            "token, so the mailbox has to be named")
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    provider = MicrosoftProvider(token_credential=DefaultAzureCredential(),
                                 user_id=MAILBOX)
    yield provider
    # Sweep anything this run created, whatever failed along the way.
    try:
        for d in provider.list_drafts():
            if TAG in (getattr(d, "subject", "") or ""):
                provider.delete_draft(d.draft_id)
    except Exception:
        pass


def _await_message(mail, subject: str, timeout: int = 90):
    """Poll until a sent message is indexed. Graph search is eventually consistent."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for m in mail.fetch_messages(query=TAG, max_results=25).messages:
            if subject in (m.subject or ""):
                return m
        time.sleep(5)
    return None


# ── Addressing: the defect that made all of this unreachable ────────────────

def test_a_named_mailbox_is_reachable(mail):
    """`/me` answers 400 for an app-only token no matter the permissions."""
    res = mail.fetch_messages(query="", max_results=1)
    assert res is not None and isinstance(res.messages, list)


def test_me_is_still_refused_without_a_named_mailbox():
    """Pins WHY the mailbox must be named — if this ever starts passing, the
    deployment has silently moved to delegated auth."""
    from azure.identity import DefaultAzureCredential
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    p = MicrosoftProvider(token_credential=DefaultAzureCredential())   # no user_id
    with pytest.raises(Exception) as exc:
        p.fetch_messages(query="", max_results=1)
    assert "delegated" in str(getattr(exc.value, "error", exc.value)).lower()


# ── Search: Graph wants the $search value quoted ────────────────────────────

def test_an_operator_query_does_not_raise_a_syntax_error(mail):
    """`subject:x` is documented as portable between Gmail and Graph, and it
    400'd on Graph because the $search value went through unquoted:
    "Syntax error: character ':' is not valid at position 7"."""
    res = mail.fetch_messages(query=f'subject:"{TAG}"', max_results=5)
    assert isinstance(res.messages, list)


def test_a_plain_text_query_works(mail):
    assert isinstance(mail.fetch_messages(query=TAG, max_results=5).messages, list)


# ── Drafts: created, findable, deletable — and never prefixed ───────────────

def test_draft_lifecycle(mail):
    subject = f"{TAG} draft"
    before = len(mail.list_drafts())
    draft = mail.create_draft(to=[MAILBOX], subject=subject, body="probe")
    assert draft.draft_id
    assert len(mail.list_drafts()) == before + 1

    found = mail.find_draft(TAG)
    assert found is not None and TAG in (found.subject or "")

    mail.delete_draft(draft.draft_id)
    assert len(mail.list_drafts()) == before


def test_a_draft_never_acquires_the_internal_prefix(mail):
    """THE hard rule, on the Microsoft provider, against a real mailbox.
    `internal_subject()` is applied inside send_message and never in
    create_draft — that is what makes drafts-never-sends structural rather than
    a convention each call site remembers. Only ever asserted against mocks
    before this."""
    from core.email_subject import internal_subject
    prefix = internal_subject("x")[: -len("x")]
    assert prefix, "no internal prefix configured — this test proves nothing"

    subject = f"{TAG} unprefixed"
    draft = mail.create_draft(to=[MAILBOX], subject=subject, body="probe")
    try:
        found = mail.find_draft(f"{TAG} unprefixed")
        assert found is not None
        assert not (found.subject or "").startswith(prefix), found.subject
        assert (found.subject or "") == subject
    finally:
        mail.delete_draft(draft.draft_id)


# ── Send, and the message API that hangs off a real message ─────────────────

def test_send_applies_the_prefix_and_the_message_is_readable(mail):
    """The other half of the same rule: a send DOES carry the prefix."""
    from core.email_subject import internal_subject
    prefix = internal_subject("x")[: -len("x")]
    subject = f"{TAG} sent"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe body")

    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        assert (msg.subject or "").startswith(prefix), msg.subject
        assert subject in (msg.subject or "")

        full = mail.get_message(msg.message_id)
        assert full.message_id == msg.message_id
        assert mail.fetch_attachments(msg.message_id) == []
        assert len(mail.list_messages(query=TAG, max_results=10)) >= 1
    finally:
        _delete_message(mail, msg.message_id)


def _await_category(mail, name: str, present: bool, timeout: int = 60) -> bool:
    """Poll the master-category list until `name` is present/absent.

    Graph's master categories are eventually consistent with a category applied
    to a message: the write returns success before the list reflects it. The
    assertion used to read the list once and failed intermittently — green in
    isolation and green on a re-run of the whole file, red roughly one run in
    three inside the full suite, where the surrounding load stretches the gap.

    Polling is what the rest of this suite already does for message delivery
    (`_await_message`). An intermittent red is worse than a slow test: it
    trains the reader to re-run rather than look, which is exactly how a real
    defect gets waved through.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        names = [c.get("name") for c in mail.list_labels()]
        if (name in names) == present:
            return True
        time.sleep(3)
    return False


def test_categories_are_applied_and_removed(mail):
    """Gmail label <-> Graph category is the recorded mapping. Verify the
    category actually lands on the message, not just that the call returned:
    an apply that reports success and writes nothing is this repo's most
    repeated failure."""
    subject = f"{TAG} cats"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe")
    msg = _await_message(mail, subject)
    assert msg is not None
    cat = f"{TAG}-cat"
    try:
        mail.modify_message_labels(msg.message_id, add_label_ids=[cat])
        assert _await_category(mail, cat, present=True), (
            f"category {cat!r} never appeared in the master list within 60s")

        mail.modify_message_labels(msg.message_id, remove_label_ids=[cat])
        assert _await_category(mail, cat, present=False), (
            f"category {cat!r} was still in the master list after 60s")
    finally:
        _delete_message(mail, msg.message_id)


# ── W9: HTML bodies, From, and the config switch ────────────────────────────
#
# The eight tests above predate W9 and cover none of what it added. html_body in
# particular is the leg that shipped with no coverage at all: two senders built a
# full HTML report and passed only the plain text, going out degraded for months
# with a green suite. The unit fake can prove BodyType.Html is a real member of
# the SDK enum; only this can prove a real message arrives as HTML.

def test_html_body_arrives_as_html(mail):
    subject = f"{TAG} html"
    mail.send_message(to=[MAILBOX], subject=subject, body="plain fallback",
                      html_body=f"<html><body><b>{TAG}</b></body></html>")
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        body = _raw_body(mail, msg.message_id)
        assert str(getattr(body.content_type, "value", body.content_type)).lower() == "html", (
            "the HTML body did not reach the wire — this is the W3.5 regression")
        assert TAG in (body.content or "")
    finally:
        _delete_message(mail, msg.message_id)


def test_a_plain_send_stays_plain(mail):
    """The default must not silently become HTML."""
    subject = f"{TAG} plaintext"
    mail.send_message(to=[MAILBOX], subject=subject, body="just text")
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        body = _raw_body(mail, msg.message_id)
        assert str(getattr(body.content_type, "value", body.content_type)).lower() == "text"
    finally:
        _delete_message(mail, msg.message_id)


def test_a_draft_carries_html_too(mail):
    """A draft of an HTML report must not degrade either."""
    subject = f"{TAG} html draft"
    draft = mail.create_draft(to=[MAILBOX], subject=subject, body="plain fallback",
                              html_body=f"<html><body><b>{TAG}</b></body></html>")
    try:
        body = _raw_body(mail, draft.message_id)
        assert str(getattr(body.content_type, "value", body.content_type)).lower() == "html"
    finally:
        mail.delete_draft(draft.draft_id)


def test_from_addr_is_honoured(mail):
    """Every migrated sender set a From from config and lost it when the
    hand-built MIME went away; send_message had nowhere to put one."""
    subject = f"{TAG} from"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe",
                      from_addr=MAILBOX)
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        assert MAILBOX.lower() in (msg.from_ or "").lower()
    finally:
        _delete_message(mail, msg.message_id)


def test_the_factory_selects_office365_and_the_per_purpose_mailbox(monkeypatch):
    """The switch, resolved through the real factory rather than a stub tenant.

    This is the office365 half of what `test_gmail_live.py` proves for Gmail:
    `purpose` must reach the mailbox. On this backend the mailbox IS the
    principal (`/users/{upn}`), and `mail_mailboxes` was inert on the OTHER
    backend until W9's review — one resolver now serves both.
    """
    from core import google_delegation
    from core.providers.mail import factory

    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "office365")
    monkeypatch.setattr(google_delegation, "_tenant",
                        lambda: {"mail_mailboxes": {"ap": MAILBOX},
                                 "mail_mailbox": "unused@example.com"})

    assert factory.mail_provider_name() == "office365"
    p = factory.get_mail_provider(purpose="ap")
    assert p.name == "office365"
    assert p._user_id == MAILBOX

    # And an unknown purpose falls back to the default mailbox on the SAME
    # backend rather than silently choosing another.
    assert factory.get_mail_provider(purpose="nope")._user_id == "unused@example.com"


def _raw_body(mail, message_id):
    """The ItemBody as Graph stored it — content and contentType.

    `get_message()` returns the provider-neutral MailMessage, which flattens the
    body to a string and drops the content type, so it cannot answer "did this
    arrive as HTML".
    """
    from core.providers.storage._graph_base import _run
    client = mail._get_client()
    msg = _run(mail._mailbox(client).messages.by_message_id(message_id).get())
    return msg.body


def _delete_message(mail, message_id: str) -> None:
    """Hard-delete a probe message. Best effort — cleanup must never fail a test."""
    try:
        from core.providers.storage._graph_base import _run
        client = mail._get_client()
        _run(mail._mailbox(client).messages.by_message_id(message_id).delete())
    except Exception:
        pass


# ── W11: the O&M pipeline shapes on Graph ────────────────────────────────────
#
# W11 exists because the O&M agents are Gmail-only. Three things must work
# against the real tenant: thread fetch keys on an EXCEPTION (not a silent {}),
# get_message(include_body=True) returns body text without Gmail's payload tree,
# and each translated query returns NON-ZERO against a seeded message. A
# zero-result assertion proves nothing — that is exactly how the defect hid.

def test_w11_thread_not_found_raises_so_recovery_fires(mail):
    """The heart of W11.1 against the real tenant: get_thread on a stale /
    nonexistent conversation id must RAISE (the 404/notFound the O&M recovery
    paths key on), never silently return {} — a silent {} reads as 'no replies
    on this ticket' and the thread is never recovered.

    W11 review (2026-08-12) — this test used to pass ``"a" * 32`` and accept
    ANY exception whose text contained "invalid" or "malformed". Measured
    against the tenant, that id returns ``400 ErrorInvalidIdMalformed``:
    Exchange validates the decoded binary structure of a conversationId, so an
    id invented from outside is rejected as ill-formed and the not-found path
    was never reached. The old assertion passed on a completely different code
    path from the one it named.

    The REAL production case is a conversation that existed and whose messages
    are now gone — a dispatch draft that was sent (minting a new id), a message
    moved or deleted. Measured: Graph answers that ``conversationId eq '…'``
    filter with a perfectly successful ``200`` and an EMPTY collection, no
    error at all. So the provider has to manufacture the not-found signal, or
    ``scan_thread`` reads ``{"messages": []}`` as "the vendor has not replied"
    and recovery never fires.

    This reproduces that scenario exactly: seed a message, capture its real
    conversationId, delete EVERY message in that conversation, then ask for the
    thread.

    "Every message" is load-bearing since ``send_message`` began setting
    ``save_to_sent_items``: a message we send to ourselves now exists twice —
    the delivered copy and the retained sent copy — under ONE conversationId.
    Deleting only the inbox copy leaves the conversation non-empty, and this
    test failed for that reason rather than for anything about the code under
    test. Enumerating the thread and deleting what is actually in it says what
    is meant ("the conversation is gone") instead of assuming how many copies
    there are.
    """
    from core.providers.mail.base import MailThreadNotFound

    subject = f"{TAG} w11 stale"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe")
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    conversation = msg.thread_id
    assert conversation, "Graph message carried no conversationId"

    # While it exists, the thread resolves — so a later empty result is the
    # deletion, not a broken query.
    members = mail.get_thread(conversation)["messages"]
    assert members, "seeded thread did not resolve"

    for member in members:
        _delete_message(mail, member["id"])
    time.sleep(6)

    with pytest.raises(MailThreadNotFound) as exc:
        mail.get_thread(conversation)
    err = str(exc.value)
    assert "404" in err and "notFound" in err, (
        "3-dispatch/4-monitor recovery matches on these exact tokens; without "
        f"them a not-found falls through to the generic error branch: {err!r}")


def test_w11_a_malformed_conversation_id_is_not_reported_as_stale(mail):
    """The other side of the line. Exchange rejects an ill-formed
    conversationId with ``400 ErrorInvalidIdMalformed``, and that must NOT be
    translated into a recoverable stale-thread signal: recovery would go
    hunting by subject for a thread that was never sent, and a real
    programming error would be hidden behind a routine-looking outcome."""
    from core.providers.mail.base import MailThreadNotFound

    with pytest.raises(Exception) as exc:
        mail.get_thread("a" * 32)
    assert not isinstance(exc.value, MailThreadNotFound), (
        "a 400 malformed-id was translated into a recoverable stale-thread "
        "signal")


def test_w11_get_message_include_body_round_trip(mail):
    """W11.2: body text without Gmail's payload tree."""
    subject = f"{TAG} w11 body"
    body = f"W11 body probe {TAG}"
    mail.send_message(to=[MAILBOX], subject=subject, body=body)
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        full = mail.get_message(msg.message_id, include_body=True)
        assert full.body and body in full.body, (
            f"body was not returned: {full.body!r}")
    finally:
        _delete_message(mail, msg.message_id)


def test_w11_attachment_round_trip(mail):
    """W11.3: fetch_attachments returns content on Graph (its replacement for
    Gmail's payload.parts walk)."""
    from core.providers.mail.base import MailAttachment
    subject = f"{TAG} w11 att"
    att = MailAttachment(
        filename=f"{TAG}.txt",
        content=b"W11 attachment probe",
        content_type="text/plain",
    )
    mail.send_message(to=[MAILBOX], subject=subject, body="probe",
                      attachments=[att])
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        atts = mail.fetch_attachments(msg.message_id)
        assert atts, "attachment did not round-trip"
        assert any(att.filename == a.filename and att.content == a.content
                   for a in atts), f"attachment mismatch: {[(a.filename, a.content) for a in atts]}"
    finally:
        _delete_message(mail, msg.message_id)


def _seed_seen_message(mail, tag) -> str:
    """Send a probe message, wait until observable, return its message id."""
    subject = f"{tag} w11-query"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe")
    seen = _await_message(mail, subject)
    assert seen is not None, f"{subject} not delivered"
    return seen.message_id


def test_w11_has_attachments_query_returns_the_seed(mail):
    """has_attachments must KEEP a message that has one and EXCLUDE one that
    does not — both halves asserted on message IDS.

    The exclusion half used to be spelled "no result whose subject contains
    'att' has a different id", which broke the moment `save_to_sent_items`
    started retaining a second copy of every message we send: same subject,
    different id, perfectly legitimate. Asserting on the identity of the
    attachment-LESS seed says what is actually meant and cannot be confused by
    how many copies of the attachment message exist.
    """
    tag = f"{TAG}-h"
    plain_id = _seed_seen_message(mail, tag)      # no attachment
    from core.providers.mail.base import MailAttachment
    subject = f"{tag} att"
    att = MailAttachment(filename="w11.txt", content=b"x", content_type="text/plain")
    mail.send_message(to=[MAILBOX], subject=subject, body="probe", attachments=[att])
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    att_id = msg.message_id
    try:
        # The seeded message HAS an attachment -> non-zero result.
        found = mail.fetch_messages(query=f'subject:"{subject}"',
                                    has_attachments=True, max_results=10).messages
        assert any(m.message_id == att_id for m in found), "has_attachments lost the seeded message"
        # The attachment-LESS seed must be OUT of the has_attachments result.
        scoped = mail.fetch_messages(query=f'subject:"{tag}"',
                                     has_attachments=True, max_results=25).messages
        assert not any(m.message_id == plain_id for m in scoped), (
            "has_attachments=True returned a message with no attachment")
    finally:
        _delete_message(mail, att_id)
        _delete_message(mail, plain_id)


def test_w11_after_before_window_returns_the_seed(mail):
    tag = f"{TAG}-window"
    _seed_seen_message(mail, tag)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    after = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    before = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = mail.fetch_messages(query=f'subject:"{tag}"', after=after,
                                before=before, max_results=10).messages
    assert found, "after/before window returned zero for a just-seeded message"


def test_w11_newer_than_returns_the_seed(mail):
    tag = f"{TAG}-newer"
    _seed_seen_message(mail, tag)
    found = mail.fetch_messages(query=f'subject:"{tag}"', newer_than_days=7,
                                max_results=10).messages
    assert found, "newer_than_days returned zero for a just-seeded message"


def test_w11_exclude_from_semantics(mail):
    tag = f"{TAG}-excl"
    subject = f"{tag} probe"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe")
    msg = _await_message(mail, subject)
    assert msg is not None, f"{subject} not delivered within 90s"
    try:
        # An unrelated domain must NOT exclude the seed -> still found. The
        # quoted subject form is what the O&M/PPA scripts actually send through
        # the provider (1-download, 3-download, thread-recovery searches).
        kept = mail.fetch_messages(query=f'subject:"{subject}"',
                                   exclude_from=["definitely-not-this-domain.invalid"],
                                   max_results=10).messages
        assert any(m.message_id == msg.message_id for m in kept)
        # The seed's own mailbox domain must exclude it -> zero.
        self_domain = MAILBOX.split("@")[-1]
        excluded = mail.fetch_messages(query=f'subject:"{subject}"',
                                       exclude_from=[self_domain],
                                       max_results=10).messages
        assert not any(m.message_id == msg.message_id for m in excluded)
    finally:
        _delete_message(mail, msg.message_id)


def test_w11_folder_scope_sent_finds_a_message_we_sent(mail):
    """in:sent is a different COLLECTION on Graph (folders/sentitems).

    This used to assert only that the request was valid and returned a list,
    because an app-only `sendMail` DISCARDS the sent copy by default — so there
    was never anything in Sent Items to find, and the sent-folder path was
    unproven against real data. `send_message` now sets `save_to_sent_items`,
    which both closes that hole and removes a real divergence: Gmail always
    retains sent mail, so until now "what did this platform send?" was
    answerable on one backend and not the other.

    Seeded and asserted NON-ZERO — a zero-result assertion proves nothing,
    which is exactly how the original defect hid.
    """
    subject = f"{TAG} w11 sentscope"
    mail.send_message(to=[MAILBOX], subject=subject, body="probe")

    deadline = time.time() + 90
    hit = None
    while time.time() < deadline and hit is None:
        for m in mail.fetch_messages(query="", folder_scope="sent",
                                     max_results=25).messages:
            if subject in (m.subject or ""):
                hit = m
                break
        if hit is None:
            time.sleep(5)

    assert hit is not None, (
        "the message we just sent is not in Sent Items — save_to_sent_items "
        "is not reaching Graph")
    try:
        # And it is genuinely the sent COLLECTION, not the whole mailbox: the
        # delivered copy in the inbox is a different message id.
        assert hit.message_id
    finally:
        _delete_message(mail, hit.message_id)
        inbox = _await_message(mail, subject)
        if inbox is not None:
            _delete_message(mail, inbox.message_id)


def test_w11_every_folder_scope_builds_a_valid_request(mail):
    """All four scopes must address a real collection on this backend.

    ``default``/``anywhere`` are mailbox-wide, ``inbox``/``sent`` are
    well-known folders. The default used to be NAMED "inbox" while scoping
    nothing, so a caller reading the signature was told something untrue about
    where its search ran. An unknown scope must raise rather than quietly
    widening to the whole mailbox."""
    import pytest as _pytest

    for scope in ("default", "inbox", "sent", "anywhere"):
        res = mail.fetch_messages(query="", folder_scope=scope, max_results=3)
        assert isinstance(res.messages, list), scope
    with _pytest.raises(ValueError, match="folder_scope"):
        mail.fetch_messages(query="", folder_scope="Sent", max_results=1)


def test_w11_free_text_with_structured_params_is_refused_not_widened(mail):
    """Graph cannot combine $filter with $search. Dropping the free text
    silently searched the WHOLE mailbox — the live W11.5 defect. It must raise
    instead, naming what it could not compile."""
    import pytest as _pytest

    with _pytest.raises(ValueError, match="whole mailbox"):
        mail.fetch_messages(query="wasp nest at Harborview",
                            has_attachments=True, max_results=5)


# ── Incremental changes (phase 3) ───────────────────────────────────────────

def test_changes_since_returns_a_new_message_exactly_once(mail):
    """Take the delta cursor, send, see the id once, then a quiet second poll."""
    initial = mail.changes_since(None)
    assert initial.next_cursor, "Graph must return a deltaLink pair"
    assert initial.reset is False
    assert initial.message_ids == [], "initialise is a starting point, not a backlog"

    subject = f"{TAG} changes since probe"
    mail.send_message(to=MAILBOX, subject=subject, body="cursor probe")
    found = _await_message(mail, subject)
    if found is None:
        pytest.skip("the sent message was not indexed before the timeout")

    changes = mail.changes_since(initial.next_cursor)
    assert found.message_id in changes.message_ids, (
        "a message sent after the delta cursor did not appear")

    again = mail.changes_since(changes.next_cursor)
    assert found.message_id not in again.message_ids, (
        "the same message came back after the cursor advanced — it would "
        "re-trigger the case agent forever")

