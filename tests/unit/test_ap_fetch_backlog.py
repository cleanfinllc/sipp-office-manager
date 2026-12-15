"""Nothing may fall out of the AP intake queue unseen.

A message leaves `step1_fetch`'s Gmail query only when it gets the Completed
label. Two paths let a message stay in the query forever while never being
processed again — both were live, and between them 23 of the 29 pending
messages were stuck, hiding 11 real vendor invoices (AlsoEnergy renewals,
Google Voice) plus the Panel Polishers bill that prompted the investigation.

2026-08-10 (backlog W3.4): step1_fetch was migrated off raw googleapiclient
onto the provider-neutral MailProvider interface (user-approved). This test
re-points its assertions at the MailProvider call shapes while preserving the
exact same behavioural invariants: page-through continuation, oldest-first
drain, error-retry (never treat an error as done), label self-heal on the
skip path, and latest-row dedup. The behavioural contract is unchanged; only
the literal transport targets moved.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "ap-checker" / "scripts" / "step1_fetch.py"
SRC = SCRIPT.read_text()


@pytest.fixture(scope="module")
def fetch_src() -> str:
    return SRC


def test_gmail_listing_follows_next_page_token(fetch_src):
    """One unpaginated call returns only the newest slice.

    Gmail caps a response well below maxResults and signals the rest with
    nextPageToken. Since an unprocessed message keeps matching the query, older
    mail was starved permanently as newer mail arrived ahead of it. On
    MailProvider this continuation token is `MailSearchResult.next_page_token`.
    """
    assert "next_page_token" in fetch_src, (
        "fetch_messages must surface a continuation token (next_page_token) — "
        "a single unpaginated call silently truncates the backlog"
    )
    assert "page_token=page_token" in fetch_src


def test_backlog_is_drained_oldest_first(fetch_src):
    """If a run is cut short, the mail left behind should be the newest — the
    next run sees that anyway. Draining newest-first strands the oldest."""
    assert "messages.reverse()" in fetch_src


def test_a_previous_error_is_retried_not_treated_as_done(fetch_src):
    """`SELECT id FROM ap_scan_log WHERE gmail_message_id = ?` matched ANY prior
    row, so a message that errored once was skipped on every later run. An error
    is a reason to retry; recording it and moving on is how a failed fetch turns
    into a lost invoice."""
    assert "if prior_result not in RETRY_RESULTS:" in fetch_src, (
        "dedup must not skip messages whose last scan result was 'error'"
    )
    assert 'RETRY_RESULTS = ("error", "requeued")' in fetch_src
    assert "Retrying message" in fetch_src


def test_skipped_message_is_still_labelled(fetch_src):
    """The dedup `continue` used to fire before the Completed label was applied.
    A run that died between the scan-log write and the label call left the
    message matching the query forever: skipped by dedup, so never labelled, so
    never dropped. The skip path must self-heal the label. On MailProvider the
    self-heal is `modify_message_labels(..., add_label_ids=...)`."""
    # Isolate the dedup block: from the prior-scan lookup to the `continue`.
    block = re.search(
        r"prior = conn\.execute\(.*?\n\s+continue\n", fetch_src, re.S)
    assert block, "dedup block not found — did the structure change?"
    body = block.group(0)
    assert "add_label_ids" in body, (
        "the skip path must re-apply the Completed label, otherwise a message "
        "whose labelling failed is examined on every run and never cleared"
    )


def test_dedup_reads_the_most_recent_scan_result(fetch_src):
    """A message retried after an error accumulates several scan_log rows; the
    decision must use the latest, not an arbitrary one."""
    assert "ORDER BY id DESC LIMIT 1" in fetch_src

# ── The work queue is structural, not a Gmail query string ───────────────────

def test_ap_intake_asks_for_the_queue_structurally():
    """`label:X -label:X/Completed` is Gmail-only: KQL has no `label:` and no
    leading-minus negation, so AP intake could never run on Outlook. The queue
    is now expressed as labels/exclude_labels and each provider compiles its own
    dialect."""
    src = (ROOT / "modules/ap-checker/scripts/step1_fetch.py").read_text()
    import re
    code = re.sub(r"#.*", "", src)
    assert "labels=[source_label]" in code
    assert "exclude_labels=[completed_label]" in code
    assert not re.search(r'f?["\']label:\{', code), \
        "the Gmail query string is back — that pins AP intake to Gmail"


def test_both_providers_compile_the_same_queue():
    """Same call, two dialects. If either drifts, one backend silently returns
    the wrong set — and for a work queue that means either reprocessing
    everything or starving it."""
    from core.providers.mail.gmail_provider import GmailProvider
    from core.providers.mail.microsoft_provider import _category_filter

    src, done = "Acme-invoice", "Acme-invoice/Completed"
    assert GmailProvider._compile_query("", [src], [done]) == \
        "label:Acme-invoice -label:Acme-invoice/Completed"
    assert _category_filter([src], [done]) == (
        "categories/any(c:c eq 'Acme-invoice') and "
        "not(categories/any(c:c eq 'Acme-invoice/Completed'))")


def test_gmail_hyphenates_labels_with_spaces():
    """Gmail query labels cannot contain spaces; step1_fetch used to do this
    inline and it moved into the provider with the query."""
    from core.providers.mail.gmail_provider import GmailProvider
    assert GmailProvider._compile_query("", ["AP Inbox"], ["AP Inbox/Done"]) == \
        "label:AP-Inbox -label:AP-Inbox/Done"


def test_odata_literals_are_quote_escaped():
    """A category with an apostrophe would otherwise break the filter — or, in
    the wrong hands, extend it."""
    from core.providers.mail.microsoft_provider import _category_filter
    assert _category_filter(["O'Brien"], []) == "categories/any(c:c eq 'O''Brien')"


def test_free_text_and_labels_can_combine_on_gmail():
    from core.providers.mail.gmail_provider import GmailProvider
    assert GmailProvider._compile_query("has:attachment", ["X"], []) == \
        "has:attachment label:X"
