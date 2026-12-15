"""Stale-thread-id recovery — ONE definition, both O&M scripts import it.

``3-dispatch.py`` and ``4-monitor-threads.py`` both resolve a stored
``incident_tracker.gmail_thread_id`` before threading a draft onto it. Both
had their own verbatim copy of the predicate and the recovery search; the two
copies of ``_recover_thread_id`` had already drifted in their comments by the
time this module was written. Same rule as ``core/inverter_names.py``,
``core/gcp_jobs.py`` and ``CRITICAL_CHECKS``: one definition, the readers
import it.

**Why a draft id is stored as a thread id at all.** The first dispatch is a
Gmail *draft*, and a fresh draft's ``threadId`` is its own id — so
``3-dispatch.py::draft_email`` stores ``draft.draft_id``. Once a human sends
that draft the draft thread is destroyed and Gmail mints a new sent-message
thread, leaving the stored id dangling.

**Gmail answers a dangling draft id with 400, not 404.** A real Gmail thread
id is 16 hex characters; a draft id is ``r`` + a *signed* int64 rendered in
decimal, so Gmail rejects it as malformed rather than missing. The recovery
branch used to match only ``404``/``notFound``, so the 2026-08-17 om_threads
run (stored id ``r2700000000000000001``) fell through to the loud-error branch
and never recovered.

**The sign matters.** ``^r\\d+$`` matches only the positive half. Real Gmail
draft ids include ``r-1100000000000000002``; roughly half of them are
negative, and under the narrow pattern every one of those would reproduce the
2026-08-17 defect exactly. The pattern is ``^r-?\\d+$``.

A 400 on any *other* id shape stays a genuine programming error and must stay
loud — ``gmail_provider.py`` deliberately does not translate 400 to not-found
(CLAUDE.md *An id you invented is not a test of "not found"*).
"""
from __future__ import annotations

import re

# ``r`` + a signed int64 in decimal. The ``-?`` is load-bearing: see module
# docstring. Anchored, so a hex thread id can never match.
DRAFT_ID_RE = re.compile(r"^r-?\d+$")


def is_draft_id(thread_id) -> bool:
    """True when ``thread_id`` has the Gmail DRAFT id shape (``r<signed int>``)."""
    return bool(thread_id) and DRAFT_ID_RE.match(str(thread_id)) is not None


def is_stale_thread_error(err_str: str, thread_id) -> bool:
    """True when the stored thread id is a stale draft id recovery can fix.

    - ``404``/``notFound`` — the draft was sent and its thread replaced.
      Recoverable whatever the id shape (the pre-existing path).
    - ``400`` / ``Invalid id value`` — recoverable ONLY when the stored id has
      the draft-id shape. A 400 on a well-formed (hex) thread id is an
      unexpected failure and stays loud.
    """
    if "404" in err_str or "notFound" in err_str:
        return True
    if "400" in err_str or "invalid id value" in err_str.lower():
        return is_draft_id(thread_id)
    return False


def recover_thread_id(gmail, conn, incident, indent: str = "  ", *,
                      raise_on_error: bool = False) -> str | None:
    """Look up the real Gmail thread after a stale-draft-id failure.

    Searches Sent first, then anywhere, by the exact dispatch subject recorded
    in ``dispatch_log``. Returns the replacement thread id, or None when no
    sent thread exists yet (the dispatch draft was never sent).

    ``indent`` only controls the failure print, so each caller keeps its own
    log gutter — it is not behaviour.

    ``raise_on_error``: a failed SEARCH is not "no sent thread". By default it
    is printed and None returned (the dispatch/monitor callers' behaviour);
    the case file passes True so a mailbox outage is reported as unreachable,
    not as "the draft was never sent".
    """
    row = conn.execute("""
        SELECT subject FROM dispatch_log
        WHERE incident_id = ? AND action IN ('dispatch_draft', 'visit_addon_draft')
        ORDER BY sent_at DESC LIMIT 1
    """, (incident["incident_id"],)).fetchone()

    if not row or not row["subject"]:
        return None

    # Strip any leading test prefix like "[TEST] " before searching
    subject = re.sub(r'^\[.*?\]\s*', '', row["subject"]).strip()
    if not subject:
        return None

    try:
        # Search Sent first, then any folder. folder_scope is portable across
        # backends (W11.4); `in:sent` was Gmail-only and returned zero rows
        # silently on Graph.
        for scope in ("sent", "anywhere"):
            # hydrate=False: MailMessage.thread_id is carried by the list
            # response on both backends, so no second fetch is needed.
            page = gmail.fetch_messages(query=f'subject:"{subject}"',
                                        max_results=5, folder_scope=scope,
                                        hydrate=False)
            if page.messages:
                # thread_id, NOT raw["threadId"]: `raw` is Gmail's list stub on
                # Gmail and Graph's additional_data on Outlook, which never
                # carries a thread id — so the raw lookup made recovery return
                # None on every Outlook run, and W11.1's raise dead-ended here.
                recovered = page.messages[0].thread_id
                if recovered:
                    return recovered
    except Exception as exc:
        if raise_on_error:
            raise
        print(f"{indent}(!) Thread recovery search failed: {exc}")

    return None


def record_recovered_thread(conn, incident, stale_id, recovered) -> int:
    """Store a recovered thread id on EVERY ticket that shared the stale one.

    A grouped dispatch puts one draft id on every ticket in the visit. Updating
    only the ticket being examined left its siblings on the dead draft id, and
    the next pass cleared them to NULL — after which nothing ever retried, so
    the six Pine Hollow tickets drafted together on 2026-09-10 lost their thread
    for good and the thread monitor stopped seeing replies for them.
    """
    cur = conn.execute(
        "UPDATE incident_tracker SET gmail_thread_id = ? "
        "WHERE incident_id = ? OR (gmail_thread_id = ? AND ? IS NOT NULL)",
        (recovered, incident["incident_id"], stale_id, stale_id))
    return getattr(cur, "rowcount", 0) or 0
