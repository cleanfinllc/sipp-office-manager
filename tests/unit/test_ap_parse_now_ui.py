"""The AP Invoices "Parse now" UI is pinned at the source level.

The dashboard template has no JS unit harness (CLAUDE.md), so the wiring that
matters is asserted against `dashboard.html` itself — the same technique the
fetch-mail button uses. Each assertion names the failure it prevents, so a
future edit that "simplifies" the button fails here instead of in production.
"""
from __future__ import annotations

from pathlib import Path

HTML = (Path(__file__).resolve().parents[2]
        / "dashboard" / "templates" / "dashboard.html").read_text()


def test_fetched_rows_offer_parse_now_to_actors():
    """A `fetched` row used to be dead text ("Queued for parse") with no action.

    It now offers ▶ Parse now to admin/finance, and honest text to everyone
    else — a button a non-actor cannot use is the same dead end.
    """
    assert "ap-action-btn ap-parse-btn" in HTML
    assert "apParseOne(" in HTML
    assert "Awaiting parse" in HTML
    assert "Queued for parse" not in HTML, (
        "the static 'Queued for parse' label was the bug: a row sat queued for "
        "six days with no way to act on it"
    )


def test_the_bulk_button_is_wired_and_counted():
    assert 'id="ap-parse-queued-btn"' in HTML
    assert "apParseQueued(" in HTML
    assert "Parse queued (" in HTML, "the button must show how many rows it will parse"


def test_one_shared_request_helper():
    """Both screens must call /api/ap/parse through one function, or the two
    copies drift the first time the route's contract changes."""
    assert "async function _apParsePost(" in HTML
    # parseInvoice (Inbox Triage) and apParseOne (AP Invoices) both route through it.
    assert HTML.count("_apParsePost(") >= 3, (
        "_apParsePost must be defined once and called by parseInvoice, "
        "apParseOne and apParseQueued"
    )
    # The raw fetch to /api/ap/parse must live in exactly one place.
    assert HTML.count("fetch('/api/ap/parse'") == 1, (
        "the /api/ap/parse request belongs in _apParsePost only"
    )


def test_parse_and_fetch_share_one_busy_state():
    """Parse-now and Fetch-from-email share the server-side run lock, so they
    must share the client busy state — otherwise the second click gets a 409."""
    assert "let _apParseBusy = false;" in HTML
    assert "function _apSetAllBusy(" in HTML
    assert "document.querySelectorAll('.ap-parse-btn')" in HTML
    # The fetch trigger uses the shared helper, not the fetch-only one.
    assert "_apSetAllBusy(true, '⏳ Starting…')" in HTML
    assert "_apFetchSetBusy(true, '⏳ Starting…')" not in HTML
