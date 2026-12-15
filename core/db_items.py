"""per_item — run each unit of work in its own SAVEPOINT.

Many agents do one transaction for a whole batch and one ``commit()`` at the
end. A server-side error in item N aborts the transaction, so the handler's own
INSERT raises ``InFailedSqlTransaction`` and every earlier item is lost; a run
killed at the Cloud Run timeout loses everything it already did. AP Step 2
solved this with a hand-written ``SAVEPOINT step2_row``; this is that pattern as
a reusable context manager (design decision D3).

Rule that goes with it — **commit, then acknowledge**: an irreversible external
effect (Gmail label, Gmail draft, Drive move) happens AFTER the item's rows are
committed, never before. ``per_item`` isolates failures; it does not commit —
call ``conn.commit()`` after the ``with`` block, then act on the outside world.
"""
from __future__ import annotations

import itertools
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

import structlog

logger = structlog.get_logger(__name__)

_counter = itertools.count(1)
_SAFE = re.compile(r"[^a-zA-Z0-9_]")


@dataclass
class ItemResult:
    name: str
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _savepoint_name(name: str) -> str:
    base = _SAFE.sub("_", name or "item")[:30] or "item"
    return f"sp_{base}_{next(_counter)}"


@contextmanager
def per_item(conn, name: str = "item", *, health=None, swallow: bool = True) -> Iterator[ItemResult]:
    """SAVEPOINT around one item.

    On success the savepoint is released. On an exception the work since the
    savepoint is rolled back, the savepoint released, the failure recorded on
    ``health`` (a :class:`core.run_health.RunHealth`) and, when ``swallow`` is
    true (default), the exception is suppressed so the loop continues. With
    ``swallow=False`` it is re-raised after cleanup.

    If the rollback itself fails the connection is unusable; the ORIGINAL
    exception is re-raised so nothing is hidden.
    """
    sp = _savepoint_name(name)
    conn.execute(f"SAVEPOINT {sp}")
    result = ItemResult(name)
    try:
        yield result
    except Exception as exc:
        result.error = exc
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except Exception as cleanup_exc:
            if not _savepoint_gone(cleanup_exc):
                raise exc
            # A commit inside the block destroyed the savepoint. The failed
            # statement aborted the CURRENT transaction; clear it so the loop's
            # next item can run. Whatever was committed stays committed.
            _clear_aborted(conn)
        logger.warning("item_failed", item=name, error=f"{type(exc).__name__}: {exc}")
        if health is not None:
            health.fail(f"{name}: {type(exc).__name__}: {exc}")
        if not swallow:
            raise
    else:
        try:
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except Exception as exc:
            if not _savepoint_gone(exc):
                raise
            # Code inside the block committed (``create_draft_once`` does, twice),
            # which ends the transaction the savepoint lived in. The item's work
            # up to that commit is durable; anything written AFTER it is in a
            # transaction this failed RELEASE just aborted, so it is rolled back
            # and the item is reported — never raised, which used to abort every
            # remaining item of the batch.
            _clear_aborted(conn)
            result.error = exc
            logger.warning("item_savepoint_destroyed", item=name)
            if health is not None:
                health.fail(f"{name}: a commit inside per_item destroyed its "
                            "savepoint; work after that commit was rolled back")


def _savepoint_gone(exc: BaseException) -> bool:
    """True for Postgres 3B001 (savepoint does not exist) and for the aborted
    transaction that follows it."""
    if getattr(exc, "sqlstate", None) in ("3B001", "25P02") or \
            getattr(exc, "pgcode", None) in ("3B001", "25P02"):
        return True
    text = str(exc).lower()
    return "savepoint" in text and "does not exist" in text


def _clear_aborted(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


# ── create_draft_once ───────────────────────────────────────────────────────
#
# "Commit, then acknowledge" has a mirror image for drafts: a mail draft is an
# irreversible external effect, so the intent is written down FIRST. Without
# that, a crash (or a DB error) between ``create_draft`` and the bookkeeping
# commit leaves a Gmail draft no table knows about, and the next run creates a
# second one for the same ticket. The state machine, on ``dispatch_log.status``:
#
#   draft_pending  intent committed, draft not yet known to exist
#   draft_created  draft exists, ids recorded
#   draft_failed   the provider raised; no draft exists, a retry is safe
#
# A ``draft_pending`` row found on entry means a previous attempt died in the
# window between the two commits. We first try to ADOPT the draft (look it up by
# its exact subject); if it cannot be found we REFUSE to create another and
# raise ``DraftPendingError``, so a human checks Drafts rather than the run
# quietly duplicating a vendor email.
#
# Sends (``deliver_once(how="send"|"notify")``, 2026-12-08) use
#
#   send_pending   intent committed; the mail may or may not have left
#   sent           the provider accepted it, ids recorded
#   send_failed    Sent mail was searched and the message is not there
#
# A provider error leaves the row ``send_pending`` (a timeout can follow an
# accepted send). On the next attempt Sent mail is searched by exact subject:
# found -> adopted, absent -> marked send_failed and sent again, search error ->
# DraftPendingError. A vendor is never mailed twice on a guess.

PENDING = "draft_pending"
CREATED = "draft_created"
FAILED = "draft_failed"
# Automatic sending (2026-12-08, core/outbound_mail.py). Same shape as a draft,
# with one difference that matters: a sent email cannot be deleted, so an
# unresolved ``send_pending`` row is NEVER retried blind. It is adopted from the
# Sent folder by exact subject, or the run refuses.
SEND_PENDING = "send_pending"
SENT = "sent"
SEND_FAILED = "send_failed"

#: Statuses that mean "the mail this row describes exists" (a draft or a sent
#: message). Readers asking "was this ticket already mailed?" use this set.
DELIVERED_STATUSES = (CREATED, SENT)
_PENDING_STATUSES = (PENDING, SEND_PENDING)

#: draft  -> provider.create_draft          (a human reviews and sends)
#: send   -> provider.send_external         (vendor/offtaker, no review)
#: notify -> provider.send_message          (internal, to the admin allowlist,
#:                                           carries the internal prefix)
HOW = ("draft", "send", "notify")


class DraftPendingError(RuntimeError):
    """A previous attempt left a pending row and its mail cannot be found."""

    def __init__(self, incident_id, action, subject, log_id, sending=False):
        self.incident_id, self.action, self.subject, self.log_id = (
            incident_id, action, subject, log_id)
        where = "Sent mail" if sending else "the mailbox Drafts"
        super().__init__(
            f"{action} for incident {incident_id}: an earlier attempt (dispatch_log "
            f"{log_id}) may have left {'a sent message' if sending else 'a draft'} "
            f"with subject {subject!r}; check {where}, then resolve that row")


class DraftRecordError(RuntimeError):
    """The mail WAS created/sent but recording it failed; the ids are on the exception."""

    def __init__(self, draft_id, message_id, cause):
        self.draft_id, self.message_id = draft_id, message_id
        super().__init__(f"mail {draft_id or message_id} created but not recorded: "
                         f"{type(cause).__name__}: {cause}")


@dataclass
class DraftOutcome:
    draft_id: str | None
    message_id: str | None
    ticket_id: str | None = None
    created: bool = True          # False when an existing draft/send was adopted
    log_id: int | None = None
    sent: bool = False            # True when the mail LEFT (send / notify)
    thread_id: str | None = None  # real conversation id for a send; None for a draft


def _row_val(row, key, default=None):
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def _find_sent(provider, subject):
    """The Sent-folder message with EXACTLY this subject, or None.

    The provider's ``subject:"..."`` is a phrase match, so the result is
    re-checked for equality (the PPA step-3 lesson: a sibling LLC's subject
    contained ours).
    """
    page = provider.fetch_messages(query=f'subject:"{subject}"', max_results=10,
                                   folder_scope="sent")
    for m in getattr(page, "messages", None) or []:
        if (getattr(m, "subject", "") or "").strip() == subject.strip():
            return m
    return None


def create_draft_once(conn, provider, incident_id, action, *, to, subject, body,
                      mode, notes=None, html_body=None,
                      reuse_created_within_hours=None,
                      sign_body=None) -> DraftOutcome:
    """Create ONE draft for ``(incident_id, action)`` — ``deliver_once(how="draft")``."""
    return deliver_once(conn, provider, incident_id, action, to=to, subject=subject,
                        body=body, mode=mode, notes=notes, html_body=html_body,
                        reuse_created_within_hours=reuse_created_within_hours,
                        sign_body=sign_body, how="draft")


def deliver_once(conn, provider, incident_id, action, *, to, subject, body,
                 mode, how="draft", notes=None, html_body=None, cc=None,
                 reuse_created_within_hours=None, sign_body=None,
                 from_addr=None) -> DraftOutcome:
    """Draft or send ONE email for ``(incident_id, action)``, recording intent first.

    Commits ``conn`` twice (pending row, then final row) — the caller must not
    hold uncommitted work it cannot afford to commit. Raises the provider's own
    exception when the provider fails (the row is marked failed),
    :class:`DraftPendingError` when a prior attempt is unresolved, and
    :class:`DraftRecordError` when the mail exists but could not be recorded.

    ``how``: see :data:`HOW`. ``draft`` and ``send`` are external mail: the
    body is signed (``core.outbound_mail.sign``) unless ``sign_body=False``, and
    the From header defaults to ``outbound_email.from_email``. ``notify`` is
    internal and gets neither.

    ``reuse_created_within_hours`` closes the OTHER crash window: the mail was
    created and recorded, but the caller died before updating its own ticket, so
    the next run re-selects the same ticket. A delivered row for the same
    ``(incident_id, action)`` inside that window is returned instead of mailing
    again. Leave it ``None`` for an action that may legitimately repeat.
    """
    if how not in HOW:
        raise ValueError(f"how must be one of {HOW}, not {how!r}")
    external = how in ("draft", "send")
    if external:
        from core.outbound_mail import outbound_settings, sign
        settings = outbound_settings()
        if sign_body is not False:
            body = sign(body, settings)
        if from_addr is None:
            from_addr = settings.from_header
    if how == "notify":
        # send_message prefixes the subject; record what will actually be sent
        # so a crash can be adopted from Sent by exact subject.
        from core.email_subject import internal_subject
        subject = internal_subject(subject)

    if reuse_created_within_hours:
        prior = conn.execute(
            "SELECT log_id, gmail_draft_id, gmail_message_id, ticket_id, status "
            "FROM dispatch_log "
            "WHERE incident_id = ? AND action = ? AND status IN (?, ?) "
            "AND sent_at >= NOW() - (? * INTERVAL '1 hour') "
            "ORDER BY log_id DESC LIMIT 1",
            (incident_id, action, *DELIVERED_STATUSES,
             float(reuse_created_within_hours))).fetchone()
        if prior:
            logger.info("draft_reused", incident_id=incident_id, action=action)
            was_sent = _row_val(prior, "status") == SENT
            return DraftOutcome(_row_val(prior, "gmail_draft_id"),
                                _row_val(prior, "gmail_message_id"),
                                str(_row_val(prior, "ticket_id", "") or "") or None,
                                created=False, log_id=prior["log_id"], sent=was_sent)

    pending = conn.execute(
        "SELECT log_id, subject, ticket_id, status FROM dispatch_log "
        "WHERE incident_id = ? AND action = ? AND status IN (?, ?) "
        "ORDER BY log_id DESC LIMIT 1",
        (incident_id, action, *_PENDING_STATUSES)).fetchone()
    if pending:
        prior_subject = _row_val(pending, "subject", subject) or subject
        ticket = str(_row_val(pending, "ticket_id", "") or "") or None
        if _row_val(pending, "status") == SEND_PENDING:
            # The send may or may not have left. Sent mail decides: found ->
            # adopt it; searched and absent -> it never left, so close the row
            # and send now; the search itself failed -> we cannot tell, refuse.
            try:
                found = _find_sent(provider, prior_subject)
            except Exception as exc:
                logger.warning("send_pending_unresolvable", incident_id=incident_id,
                               action=action, error=str(exc))
                raise DraftPendingError(incident_id, action, prior_subject,
                                        pending["log_id"], sending=True) from exc
            if found is None:
                conn.execute("UPDATE dispatch_log SET status = ? WHERE log_id = ?",
                             (SEND_FAILED, pending["log_id"]))
                conn.commit()
                logger.info("send_pending_not_in_sent", incident_id=incident_id,
                            action=action, log_id=pending["log_id"])
            if found is not None:
                thread = getattr(found, "thread_id", "") or None
                conn.execute(
                    "UPDATE dispatch_log SET status = ?, gmail_message_id = ? "
                    "WHERE log_id = ?", (SENT, found.message_id, pending["log_id"]))
                conn.commit()
                logger.info("send_adopted", incident_id=incident_id, action=action,
                            message_id=found.message_id)
                return DraftOutcome(None, found.message_id, ticket, created=False,
                                    log_id=pending["log_id"], sent=True,
                                    thread_id=thread)
            pending = None                       # resolved: fall through and send
    if pending:
        prior_subject = _row_val(pending, "subject", subject) or subject
        ticket = str(_row_val(pending, "ticket_id", "") or "") or None
        found = None
        try:
            found = provider.find_draft(prior_subject)
        except Exception:
            found = None             # no lookup available: treat as not found
        if found is not None and (found.subject or "") == prior_subject:
            conn.execute(
                "UPDATE dispatch_log SET status = ?, gmail_draft_id = ?, "
                "gmail_message_id = ? WHERE log_id = ?",
                (CREATED, found.draft_id, found.message_id, pending["log_id"]))
            conn.commit()
            logger.info("draft_adopted", incident_id=incident_id, action=action,
                        draft_id=found.draft_id)
            return DraftOutcome(found.draft_id, found.message_id, ticket,
                                created=False, log_id=pending["log_id"])
        raise DraftPendingError(incident_id, action, subject, pending["log_id"])

    sending = how != "draft"
    row = conn.execute(
        "INSERT INTO dispatch_log (incident_id, action, mode, to_email, subject, "
        "notes, status) VALUES (?,?,?,?,?,?,?) RETURNING log_id, ticket_id",
        (incident_id, action, mode, to if isinstance(to, str) else ", ".join(to),
         subject, notes, SEND_PENDING if sending else PENDING)).fetchone()
    log_id = row["log_id"]
    ticket_id = str(_row_val(row, "ticket_id", "") or "") or None
    conn.commit()                                   # intent is durable BEFORE the mail

    kwargs = {"to": to, "subject": subject, "body": body}
    if html_body is not None:
        kwargs["html_body"] = html_body
    if from_addr:
        kwargs["from_addr"] = from_addr
    if cc and how != "notify":
        kwargs["cc"] = cc
    try:
        if how == "draft":
            made = provider.create_draft(**kwargs)
            draft_id, message_id, thread_id = made.draft_id, made.message_id, None
        elif how == "send":
            made = provider.send_external(**kwargs)
            draft_id, message_id = None, made.message_id
            thread_id = made.thread_id or None
        else:
            # send_message re-applies internal_subject(); it is idempotent.
            message_id = provider.send_message(**kwargs)
            draft_id, thread_id = None, None
    except Exception:
        if not sending:
            try:
                conn.execute("UPDATE dispatch_log SET status = ? WHERE log_id = ?",
                             (FAILED, log_id))
                conn.commit()
            except Exception:
                pass                                # stays pending: still detectable
        # A send that raised may still have been accepted (a timeout on the
        # response): the row STAYS send_pending, and the next attempt asks Sent.
        raise

    try:
        conn.execute(
            "UPDATE dispatch_log SET status = ?, gmail_draft_id = ?, "
            "gmail_message_id = ? WHERE log_id = ?",
            (SENT if sending else CREATED, draft_id, message_id, log_id))
        conn.commit()
    except Exception as exc:
        raise DraftRecordError(draft_id, message_id, exc) from exc
    return DraftOutcome(draft_id, message_id, ticket_id, created=True,
                        log_id=log_id, sent=sending, thread_id=thread_id)
