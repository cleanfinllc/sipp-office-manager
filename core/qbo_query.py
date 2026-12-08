"""The one reader for QuickBooks Online's query endpoint.

A page shorter than the page size is the ONLY end-of-results signal. QBO
returns ``totalCount`` for ``SELECT COUNT(*)`` alone; an entity query's
``QueryResponse`` carries just the entity list, ``startPosition`` and
``maxResults``.

The O&M cost fetcher and the AR deposit scan each carried a copy of a loop
that read ``totalCount`` with the page length as its default, so both stopped
after page one. The cost fetcher queries every Purchase since 2021
``ORDER BY TxnDate``: from late 2024 it saw only the 1000 OLDEST, reported no
preventive-maintenance, insurance or accounting cost since, and its
reconciliation voided two real 2025 PM rows it could no longer see. AR queries
one year per transaction type (~100 rows), so it had not yet reached the cap.

Running past ``max_pages`` raises rather than returning a truncated list: a
caller that reconciles against the result must never see a partial answer as
a complete one.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

QBO_BASE = "https://quickbooks.api.intuit.com/v3/company"
PAGE_SIZE = 1000   # QBO's maximum MAXRESULTS
MAX_PAGES = 200    # 200k rows: far past any real book, low enough to stop a runaway loop


def qbo_query(realm_id: str, access_token: str, sql: str, *,
              page_size: int = PAGE_SIZE, max_pages: int = MAX_PAGES,
              base: str = QBO_BASE) -> list:
    """Run a QBO query and return EVERY matching entity across all pages."""
    results: list = []
    start = 1
    for _ in range(max_pages):
        paged = f"{sql} STARTPOSITION {start} MAXRESULTS {page_size}"
        url = f"{base}/{realm_id}/query?query={urllib.parse.quote(paged)}&minorversion=65"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            raise RuntimeError(f"QBO API error {e.code}: {body[:300]}") from e

        qr = data.get("QueryResponse", {})
        page = next((v for v in qr.values() if isinstance(v, list)), [])
        results.extend(page)
        if len(page) < page_size:
            return results
        start += page_size
    raise RuntimeError(
        f"QBO query still returning full pages after {max_pages} pages "
        f"({len(results)} rows) — refusing to return a truncated result")
