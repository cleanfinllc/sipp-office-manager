"""One incident transition function (design decision D8).

``incident_tracker.status`` used to be rewritten by raw ``UPDATE`` statements in
five scripts, each carrying its own idea of which moves are legal, whether
``closed_at`` is stamped, and when ``ae_normal_at`` is set. Three defects came
straight from that:

* ``ae_normal_at`` was write-once. A ticket whose alert cleared and then came
  back (or whose inverter read non-working again) kept the "normal" stamp
  forever, so triage's closeout rules acted on a signal that was no longer true.
* A "Normal" CF reading closed a MONITORING ticket without ``closed_at``.
* A PENDING_CLOSEOUT ticket whose fault recurred never left PENDING_CLOSEOUT.

:func:`transition` is the single owner of: which status moves are legal,
``closed_at``, and BOTH setting and clearing ``ae_normal_at``.

Events
------
==================  ========================================================
``alert_seen``      An AE alert for this ticket is open right now.
``cf_fault``        CF reads non-working / underperforming right now.
                    Both clear ``ae_normal_at``; a PENDING_CLOSEOUT ticket
                    re-opens (DISPATCHED if a vendor was already dispatched,
                    else MONITORING) because the fault came back.
``alert_cleared``   AE says the alert is gone (API reconcile, Resolved mail).
                    Sets ``ae_normal_at`` (first writer wins).
``cf_normal``       CF reads normal. Sets ``ae_normal_at``; a ticket with a
                    vendor involved moves to PENDING_CLOSEOUT.
``closeout_ready``  Both signals present (triage Check 4) -> PENDING_CLOSEOUT.
``auto_close``      Nobody was dispatched and the unit recovered; only legal
                    from MONITORING / BATCH_QUEUE. Stamps ``closed_at``.
``batch_timeout``   MONITORING -> BATCH_QUEUE (14-day timeout).
``close``           Operator/de-dup close from any open status.
==================  ========================================================

``tests/unit/test_incident_state_ratchet.py`` fails on any NEW raw
``UPDATE incident_tracker SET status`` outside this module; the allow-list in
that test only shrinks.
"""
from __future__ import annotations

from datetime import datetime

OPEN_NO_VENDOR = ("MONITORING", "BATCH_QUEUE")
VENDOR_INVOLVED = ("DISPATCHED", "VENDOR_CONFIRMED", "PARTS_PENDING")
CLOSEOUT_SOURCES = ("MONITORING",) + VENDOR_INVOLVED

EVENTS = ("alert_seen", "cf_fault", "alert_cleared", "cf_normal",
          "closeout_ready", "auto_close", "batch_timeout", "close")


class IllegalTransition(ValueError):
    """The event is not a legal move from the incident's current status."""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row_get(row, key, default=None):
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def _plan(event: str, status: str, row, at: str):
    """Return (new_status | None, ae_normal_at_action, set_closed_at).

    ae_normal_at_action: ``"set"`` (COALESCE), ``"clear"`` or ``None``.
    """
    if status == "CLOSED":
        raise IllegalTransition(f"{event}: incident is already CLOSED")

    if event in ("alert_seen", "cf_fault"):
        new = None
        if status == "PENDING_CLOSEOUT":
            # The fault is back: it was NOT resolved. Go back to where a
            # ticket with this history would be, never stay "pending close".
            new = "DISPATCHED" if _row_get(row, "dispatch_email_sent_at") else "MONITORING"
        return new, "clear", False

    if event == "alert_cleared":
        return None, "set", False

    if event == "cf_normal":
        new = "PENDING_CLOSEOUT" if status in VENDOR_INVOLVED else None
        return new, "set", False

    if event == "closeout_ready":
        if status not in CLOSEOUT_SOURCES:
            raise IllegalTransition(f"closeout_ready is not legal from {status}")
        return "PENDING_CLOSEOUT", None, False

    if event == "auto_close":
        if status not in OPEN_NO_VENDOR:
            raise IllegalTransition(
                f"auto_close is not legal from {status}: a vendor is involved, "
                "so a human closes it")
        return "CLOSED", "set", True

    if event == "batch_timeout":
        if status != "MONITORING":
            raise IllegalTransition(f"batch_timeout is not legal from {status}")
        return "BATCH_QUEUE", None, False

    if event == "close":
        return "CLOSED", None, True

    raise IllegalTransition(f"unknown incident event {event!r}")


def transition(conn, incident, event: str, *, at: str | None = None,
               note: str | None = None) -> str:
    """Apply ``event`` to ``incident`` and return the resulting status.

    ``incident`` is a row/dict carrying ``incident_id`` (its ``status`` is
    re-read from the database, because earlier steps of the same run may have
    moved it). Writes exactly one UPDATE; commits nothing.
    """
    if event not in EVENTS:
        raise IllegalTransition(f"unknown incident event {event!r}")
    incident_id = incident["incident_id"]
    row = conn.execute(
        "SELECT status, dispatch_email_sent_at FROM incident_tracker "
        "WHERE incident_id = ?", (incident_id,)).fetchone()
    if row is None:
        raise IllegalTransition(f"incident {incident_id} does not exist")
    status = row["status"]
    stamp = at or _now()
    new_status, normal_action, set_closed = _plan(event, status, row, stamp)

    sets: list[str] = []
    params: list = []
    if new_status and new_status != status:
        sets.append("status = ?")
        params.append(new_status)
    if normal_action == "set":
        sets.append("ae_normal_at = COALESCE(ae_normal_at, ?)")
        params.append(stamp)
    elif normal_action == "clear":
        sets.append("ae_normal_at = NULL")
    if set_closed:
        sets.append("closed_at = COALESCE(closed_at, ?)")
        params.append(_now())          # when it closed, not the report date
    if note:
        sets.append("notes = COALESCE(notes || ' | ', '') || ?")
        params.append(note)
    if not sets:
        return status
    sets.append("updated_at = CURRENT_TIMESTAMP")
    conn.execute(
        f"UPDATE incident_tracker SET {', '.join(sets)} WHERE incident_id = ?",
        params + [incident_id])
    return new_status or status
