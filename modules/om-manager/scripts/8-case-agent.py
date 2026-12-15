#!/usr/bin/env python3
"""8-case-agent.py — one agent per open O&M ticket (SHADOW by default).

Woken by the pipeline (after dispatch), by new mail on a thread, by its own
follow-up timers, and by AP invoices for the assigned vendor. It reads the
complete case file and proposes the next step; ``config/om-agent.json`` decides
whether a proposal is recorded (shadow), queued (propose) or executed (auto).

It NEVER sends vendor email. Every vendor message is a draft a human sends.

Usage:
  python modules/om-manager/scripts/8-case-agent.py --open --trigger pipeline --trigger-key 2026-11-11
  python modules/om-manager/scripts/8-case-agent.py --incident 42 --trigger manual
  python modules/om-manager/scripts/8-case-agent.py --mail-poll
  python modules/om-manager/scripts/8-case-agent.py --open --dry-run

With NO mode flag (a scheduled rider passes none) this runs --mail-poll.

An EMPTY poll (no new mail on a ticket thread, no due follow-up, no new AP
invoice, nothing to retry) prints a ``SIPP_NOOP:`` line and exits 0 before the
agent (LangGraph, the model) is even imported; the supervisor then records the
run without an LLM review (``core.run_health.NOOP_MARKER``). Most of the 52
daily polls are empty, so this is where the loop's fixed cost lives.

Exit codes (stdout says so too):
  0 = ran, inputs complete
  2 = ran but DEGRADED (an LLM call failed, the mail cursor was unreachable, a
      thread was unreachable, or an execution failed) — review the reasons
  1 = crashed
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import structlog

from core.run_health import CONVENTION_NOTE, NOOP_MARKER, RunHealth

# The agent itself (LangGraph, the model client, the case builder) is imported
# LAZILY, inside the functions that run a case: an empty poll never pays for it.

logger = structlog.get_logger(__name__)

PURPOSE = "om"


def connections():
    from core.om_case.case_file import Connections
    from db.connection import get_connection
    return Connections(om=get_connection("om"), ap=get_connection("ap"),
                       office_manager=get_connection("office_manager"))


def mail_provider():
    from core.providers.mail.factory import get_mail_provider
    return get_mail_provider(purpose=PURPOSE)


# ── Cursor store (om_db.mail_cursor) ────────────────────────────────────────

def read_cursor(conn, provider_name: str, mailbox: str = "") -> str | None:
    row = conn.execute(
        "SELECT cursor FROM mail_cursor WHERE purpose = ? AND provider = ? "
        "AND mailbox = ?", (PURPOSE, provider_name, mailbox)).fetchone()
    return row["cursor"] if row else None


def write_cursor(conn, provider_name: str, cursor: str, mailbox: str = "") -> None:
    """Advance the cursor. Called ONLY after the batch's events are committed."""
    conn.execute(
        "INSERT INTO mail_cursor (purpose, provider, mailbox, cursor) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT (purpose, provider, mailbox) DO UPDATE "
        "SET cursor = EXCLUDED.cursor, updated_at = NOW()",
        (PURPOSE, provider_name, mailbox, cursor))


def _incident_for_message(conn, provider, message_id: str) -> int | None:
    """Deterministic match first: thread id on the ticket, then on evidence.

    Unthreaded vendor mail is left to the daily 6-/7- scripts — duplicating
    their intake here is how two classifiers disagree about one message.
    """
    try:
        msg = provider.get_message(message_id, include_body=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mail_message_unreadable", message_id=message_id,
                       error=f"{type(exc).__name__}: {exc}")
        return None
    thread_id = getattr(msg, "thread_id", "") or ""
    if thread_id:
        row = conn.execute(
            "SELECT incident_id FROM incident_tracker WHERE gmail_thread_id = ? "
            "ORDER BY incident_id DESC LIMIT 1", (thread_id,)).fetchone()
        if row:
            return row["incident_id"]
        row = conn.execute(
            "SELECT incident_id FROM incident_evidence WHERE thread_id = ? "
            "ORDER BY evidence_id DESC LIMIT 1", (thread_id,)).fetchone()
        if row:
            return row["incident_id"]
    return None


# ── Triggers ────────────────────────────────────────────────────────────────

def _run_one(conn, conns, provider, incident_id: int, trigger: str,
             trigger_key: str, *, dry_run: bool, health: RunHealth,
             as_of: str | None = None):
    """One case. A crash is RECORDED (retryable) and never escapes.

    One bad case used to abort the whole poll — before the mail cursor advanced,
    so it failed on the same message every 15 minutes and the timers and AP
    invoices behind it never ran.
    """
    from core.om_agent import CaseRunResult, config as agent_config, run_case
    from core.om_case.case_file import build_case_file

    health.attempt()
    try:
        case = build_case_file(incident_id, conns=conns, mail=provider, as_of=as_of)
        if case.thread_status == "unreachable":
            health.degraded(f"incident {incident_id}: thread unreachable — "
                            f"{case.thread_error}")
        result = run_case(case=case, conn=conn, provider=provider,
                          config=agent_config(), trigger=trigger,
                          trigger_key=trigger_key, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning("case_crashed", incident_id=incident_id, trigger=trigger,
                       trigger_key=trigger_key, error=reason)
        if not dry_run:
            from core.om_agent.executor import record_crash
            try:
                conn.rollback()
                record_crash(conn, incident_id=incident_id, trigger=trigger,
                             trigger_key=trigger_key, error=reason)
                conn.commit()
            except Exception as rec_exc:  # noqa: BLE001
                logger.warning("crash_not_recorded", incident_id=incident_id,
                               error=str(rec_exc))
        result = CaseRunResult(incident_id, status="failed", reason=reason)
    if result.status in ("degraded", "failed"):
        health.fail(f"incident {incident_id}: {result.reason or result.status}")
    return result


AP_WATERMARK = "ap_invoice"


def _ap_watermark(conn) -> int | None:
    row = conn.execute(
        "SELECT cursor FROM mail_cursor WHERE purpose = ? AND provider = ? "
        "AND mailbox = ''", (PURPOSE, AP_WATERMARK)).fetchone()
    return int(row["cursor"]) if row else None


def _pending_ap_invoices(conn, conns, *, dry_run: bool, health) -> list:
    """AP invoices newer than the serial-id watermark (read on the AP database).

    FIRST RUN takes a baseline: the watermark starts at today's MAX(id) and
    nothing is processed. Starting at 0 replayed every historical invoice
    through the agent — up to seven model calls per (invoice, open ticket of
    that vendor) — and restarted from 0 if that run died part-way.
    """
    if conns.ap is None:
        return []
    try:
        watermark = _ap_watermark(conn)
        if watermark is None:
            top = conns.ap.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM invoices").fetchone()
            if not dry_run:
                write_cursor(conn, AP_WATERMARK, str(int(top["max_id"])))
                conn.commit()
            return []
        return conns.ap.execute(
            "SELECT id, vendor_name FROM invoices WHERE id > ? ORDER BY id",
            (watermark,)).fetchall()
    except Exception as exc:  # noqa: BLE001
        health.degraded(f"ap_db unreadable for the invoice trigger: "
                        f"{type(exc).__name__}: {exc}")
        return []


def _match_ap_invoices(conn, invoices) -> list[tuple[dict, list[int]]]:
    """``(invoice, open incident ids of that vendor)`` — O&M database only.

    The invoices were read on the AP connection; the vendor match is here
    because Postgres cannot join across databases. An invoice no open ticket
    cares about has an empty list: it is not work.
    """
    out = []
    for inv in invoices:
        vendor_name = inv["vendor_name"] or ""
        tickets = conn.execute(
            "SELECT t.incident_id FROM incident_tracker t "
            " WHERE t.status <> 'CLOSED' AND t.vendor_id IN "
            "   (SELECT vendor_id FROM vendor_contacts WHERE company_name = ?) "
            " ORDER BY t.incident_id", (vendor_name,)).fetchall() if vendor_name else []
        out.append((inv, [t["incident_id"] for t in tickets]))
    return out


def _advance_ap_watermark(conn, matched) -> None:
    if matched:
        write_cursor(conn, AP_WATERMARK, str(max(int(inv["id"]) for inv, _ in matched)))
        conn.commit()


def _ap_invoice_triggers(conn, conns, provider, matched, *, dry_run: bool,
                         health) -> list:
    """Run the matched tickets for each new AP invoice, then advance PER INVOICE.

    The watermark is saved after EACH invoice, so a run that dies part-way
    resumes where it stopped instead of starting over.
    """
    results: list = []
    for inv, incident_ids in matched:
        for incident_id in incident_ids:
            results.append(_run_one(conn, conns, provider, incident_id,
                                    "ap_invoice", str(inv["id"]),
                                    dry_run=dry_run, health=health))
        if not dry_run:
            write_cursor(conn, AP_WATERMARK, str(int(inv["id"])))
            conn.commit()
    return results


RETRY_WINDOW_HOURS = 48
RETRY_LIMIT = 40


def _retryable_runs(conn) -> list:
    """Mail / AP runs that decided nothing (model unanswered, or crashed).

    Bounded by the FIRST attempt's age and by ``MAX_ATTEMPTS``: a re-claim
    resets ``started_at``, so a window measured on it restarted with every
    retry and never closed. Timers are not here — an unanswered timer is not
    cleared, so the due-timer query wakes it again on its own.
    """
    from core.om_agent.executor import CRASH_PREFIX, LLM_UNAVAILABLE, MAX_ATTEMPTS
    return conn.execute(
        "SELECT incident_id, trigger, trigger_key FROM agent_runs "
        " WHERE status IN ('degraded', 'failed') "
        "   AND (error = ? OR error LIKE ?) "
        "   AND trigger IN ('mail_message', 'ap_invoice') "
        "   AND attempts < ? "
        "   AND first_started_at >= NOW() - make_interval(hours => ?) "
        " ORDER BY first_started_at LIMIT ?",
        (LLM_UNAVAILABLE, CRASH_PREFIX + "%", MAX_ATTEMPTS,
         RETRY_WINDOW_HOURS, RETRY_LIMIT)).fetchall()


def _due_timers(conn, today: str) -> list:
    return conn.execute(
        "SELECT incident_id FROM incident_tracker "
        "WHERE status <> 'CLOSED' AND follow_up_at IS NOT NULL "
        "AND follow_up_at <= CAST(? AS date) ORDER BY follow_up_at",
        (today,)).fetchall()


class PollResult(list):
    """The case results, plus whether the poll found anything to do at all."""

    noop: bool = False


def run_mail_poll(conn, conns, provider, *, dry_run: bool, health: RunHealth) -> PollResult:
    """New mail + due follow-up timers + new AP invoices + retries.

    Everything that could wake a case is collected FIRST, with cheap reads; if
    none is due the poll is a no-op and returns before any case (or the agent
    module) is loaded.
    """
    results = PollResult()
    provider_name = getattr(provider, "name", "unknown")

    changes = None
    try:
        cursor = read_cursor(conn, provider_name)
        changes = provider.changes_since(cursor)
    except Exception as exc:  # noqa: BLE001
        health.degraded(f"mail cursor unreachable: {type(exc).__name__}: {exc}")

    matched: list[tuple[int, str]] = []
    if changes is not None:
        message_ids = list(changes.message_ids)
        if changes.reset:
            health.degraded(
                "mail cursor expired (reset) — ran the bounded 7-day fallback scan")
            try:
                found = provider.fetch_messages(newer_than_days=7,
                                                folder_scope="anywhere",
                                                max_results=200)
                message_ids.extend(m.message_id for m in found.messages)
            except Exception as exc:  # noqa: BLE001
                health.degraded(f"fallback mail scan failed: {exc}")
        seen: set[str] = set()
        for message_id in message_ids:
            if message_id in seen:
                continue
            seen.add(message_id)
            incident_id = _incident_for_message(conn, provider, message_id)
            if incident_id is not None:          # else: the daily 6-/7- intake owns it
                matched.append((incident_id, message_id))

    today = date.today().isoformat()
    due = _due_timers(conn, today)
    ap_matched = _match_ap_invoices(
        conn, _pending_ap_invoices(conn, conns, dry_run=dry_run, health=health))
    ap_work = any(tickets for _inv, tickets in ap_matched)
    retries = _retryable_runs(conn)

    def _advance_mail_cursor():
        if changes is not None and not dry_run and changes.next_cursor:
            # AFTER the case events are committed: commit, then acknowledge.
            conn.commit()
            write_cursor(conn, provider_name, changes.next_cursor)
            conn.commit()

    if not (matched or due or ap_work or retries):
        _advance_mail_cursor()            # the history id may move with no mail
        if not dry_run:
            _advance_ap_watermark(conn, ap_matched)   # invoices nobody needs
        results.noop = True               # ...do not make a poll "busy"
        return results

    for incident_id, message_id in matched:
        results.append(_run_one(conn, conns, provider, incident_id,
                                "mail_message", message_id,
                                dry_run=dry_run, health=health))
    _advance_mail_cursor()

    for row in due:
        result = _run_one(conn, conns, provider, row["incident_id"],
                          "timer", today, dry_run=dry_run, health=health)
        results.append(result)
        if (not dry_run and result.handled
                and result.status not in ("degraded", "failed")):
            # A timer fires ONCE — but only once it was actually HANDLED. A run
            # the model never answered, one that crashed, and one the agent being
            # DISABLED declined (``handled`` False) all keep the date, so the
            # next poll wakes it again; after MAX_ATTEMPTS the run reports
            # "already ran" and the date is cleared. Compare-and-clear, so a
            # later follow-up the run itself set survives.
            conn.execute(
                "UPDATE incident_tracker SET follow_up_at = NULL, "
                "       follow_up_reason = NULL "
                " WHERE incident_id = ? AND follow_up_at <= CAST(? AS date)",
                (row["incident_id"], today))
            conn.commit()

    results.extend(_ap_invoice_triggers(conn, conns, provider, ap_matched,
                                        dry_run=dry_run, health=health))
    for row in retries:
        results.append(_run_one(conn, conns, provider, row["incident_id"],
                                row["trigger"], row["trigger_key"],
                                dry_run=dry_run, health=health))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incident", type=int, default=None)
    parser.add_argument("--open", action="store_true", help="every non-CLOSED ticket")
    parser.add_argument("--trigger", default="manual",
                        choices=["pipeline", "mail", "timer", "ap_invoice",
                                 "manual", "replay"])
    parser.add_argument("--trigger-key", default="")
    parser.add_argument("--mail-poll", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--as-of", default=None)
    args = parser.parse_args()
    # A scheduled rider invokes this with no flags (AGENT_MODULE only), so the
    # default is the mail poll — the cadence that keeps the loop woken.
    if not (args.mail_poll or args.incident or args.open):
        args.mail_poll = True

    if args.as_of and not args.dry_run:
        print("--as-of implies --dry-run; refusing to replay against live data.")
        return 2

    health = RunHealth(name="om_case_agent")

    # A DISABLED agent does nothing at all — before any read. It used to poll
    # anyway: a due follow-up kept its date (correctly — nothing handled it), so
    # every 15-minute poll found it, was "busy", and built full case files (DB
    # reads, a Gmail thread fetch) only to skip each one.
    # Only the batch modes: a single --incident run (the dashboard's Ask agent)
    # goes through run_case, which closes the dashboard's queued row with the
    # reason instead of leaving it to age into "never started".
    from core.config_loader import get_config
    if ((args.mail_poll or args.open) and not args.incident
            and not (get_config("om-agent") or {}).get("enabled", True)):
        print(f"{NOOP_MARKER} the agent is disabled in om-agent.json — nothing read, "
              "nothing consumed (due follow-ups and new mail wait for it).")
        print(CONVENTION_NOTE)
        health.print_summary()
        return 0

    conns = connections()
    conn = conns.om
    try:
        provider = mail_provider()
    except Exception as exc:  # noqa: BLE001
        provider = None
        health.degraded(f"mail provider unavailable: {type(exc).__name__}: {exc}")

    results: list = []
    if args.mail_poll:
        if provider is None:
            health.degraded("--mail-poll needs a mail provider; nothing polled")
        else:
            results = run_mail_poll(conn, conns, provider, dry_run=args.dry_run,
                                    health=health)
            if getattr(results, "noop", False) and health.exit_code() == 0:
                print(f"{NOOP_MARKER} nothing to do — no new mail on a ticket thread, "
                      "no due follow-up, no new AP invoice, no run to retry.")
                print(CONVENTION_NOTE)
                health.print_summary()
                return 0
    elif args.incident:
        results = [_run_one(conn, conns, provider, args.incident, args.trigger,
                            args.trigger_key or "manual", dry_run=args.dry_run,
                            health=health, as_of=args.as_of)]
    elif args.open:
        from core.om_agent import config as agent_config, run_open_cases
        results = run_open_cases(conns=conns, conn=conn, provider=provider,
                                 config=agent_config(), trigger=args.trigger,
                                 trigger_key=args.trigger_key or date.today().isoformat(),
                                 dry_run=args.dry_run, as_of=args.as_of)
        for r in results:
            health.attempt()
            if r.status in ("degraded", "failed"):
                health.fail(f"incident {r.incident_id}: {r.reason or r.status}")
    else:
        parser.print_help()
        return 1

    total_tokens = 0
    for r in results:
        usage = r.usage or {}
        total_tokens += (int(usage.get("prompt_tokens") or 0)
                         + int(usage.get("output_tokens") or 0))
        print(f"[case {r.incident_id}] {r.status}"
              + (f" — {r.reason}" if r.reason else ""))
        for p in r.proposals or []:
            state = p.get("status") or ("allowed" if p.get("allowed") else "blocked")
            line = (f"    {p.get('action')} mode={p.get('mode')} status={state}")
            if p.get("blocked_reason"):
                line += f" blocked={p['blocked_reason']}"
            if p.get("rationale"):
                line += f" — {str(p['rationale'])[:160]}"
            print(line)
    print(f"cases={len(results)} tokens={total_tokens}")
    print(CONVENTION_NOTE)
    health.print_summary()
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())


