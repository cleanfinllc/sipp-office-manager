"""The QBO query reader returns every page, not just the first.

QBO's query endpoint returns ``totalCount`` only for ``SELECT COUNT(*)``. An
entity query's ``QueryResponse`` carries the entity list plus
``startPosition`` / ``maxResults`` — nothing that says how many rows exist in
all. Two copies of the reader (O&M ``fetch-qbo-costs.py``, AR
``2-scan-qbo.py``) read ``totalCount`` with the page length as its default, so
they concluded page one was everything. In production the cost fetcher got
exactly 1000 purchases (the oldest — the query is ``ORDER BY TxnDate``), its
newest PM payment was 2024-12-30, and its reconciliation voided two real 2025
PM rows it could no longer see.

The cost-fetcher tests replace ``_qbo_query`` wholesale, which is why none of
them noticed. These drive the real loop against responses shaped like QBO's.
"""
from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core import qbo_query as qq  # noqa: E402
from core.script_loader import load_script  # noqa: E402

PAGE = 3  # small page so the multi-page cases stay readable


def _qbo_page(entity, rows, start):
    """A QueryResponse as QBO sends it for an entity query: no totalCount."""
    if not rows:
        return {"QueryResponse": {}, "time": "2026-12-01T21:00:00.000-08:00"}
    return {"QueryResponse": {entity: rows, "startPosition": start, "maxResults": len(rows)},
            "time": "2026-12-01T21:00:00.000-08:00"}


def _serve(monkeypatch, total_rows, entity="Purchase"):
    """Fake urlopen over ``total_rows`` entities; returns the STARTPOSITIONs requested."""
    rows = [{"Id": str(i), "TxnDate": "2025-01-01"} for i in range(1, total_rows + 1)]
    requested = []

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req):
        query = urllib.parse.unquote(urllib.parse.urlparse(req.full_url).query)
        start = int(re.search(r"STARTPOSITION (\d+)", query).group(1))
        size = int(re.search(r"MAXRESULTS (\d+)", query).group(1))
        requested.append(start)
        return _Resp(json.dumps(_qbo_page(entity, rows[start - 1:start - 1 + size], start)).encode())

    monkeypatch.setattr(qq.urllib.request, "urlopen", fake_urlopen)
    return requested


@pytest.mark.parametrize("total", [7, 6, 3, 2, 0])
def test_every_row_is_returned_whatever_the_page_alignment(monkeypatch, total):
    _serve(monkeypatch, total)
    got = qq.qbo_query("realm", "token", "SELECT * FROM Purchase ORDER BY TxnDate", page_size=PAGE)
    assert [r["Id"] for r in got] == [str(i) for i in range(1, total + 1)]


def test_a_full_first_page_is_not_mistaken_for_the_end(monkeypatch):
    """The production defect: page one was exactly the page size and the loop stopped."""
    requested = _serve(monkeypatch, 7)
    got = qq.qbo_query("realm", "token", "SELECT * FROM Purchase ORDER BY TxnDate", page_size=PAGE)
    assert len(got) == 7
    assert requested == [1, 4, 7]


def test_an_exact_multiple_ends_on_the_empty_page(monkeypatch):
    requested = _serve(monkeypatch, 6)
    assert len(qq.qbo_query("realm", "token", "SELECT * FROM Purchase", page_size=PAGE)) == 6
    assert requested == [1, 4, 7]


def test_a_runaway_loop_raises_instead_of_truncating(monkeypatch):
    _serve(monkeypatch, 50)
    with pytest.raises(RuntimeError, match="truncated"):
        qq.qbo_query("realm", "token", "SELECT * FROM Purchase", page_size=PAGE, max_pages=2)


@pytest.mark.parametrize("script, name", [
    ("modules/om-manager/scripts/fetch-qbo-costs.py", "fetch_qbo_costs_reader_check"),
    ("modules/ar-checker/scripts/2-scan-qbo.py", "scan_qbo_reader_check"),
])
def test_both_qbo_scripts_use_the_core_reader(script, name):
    mod = load_script(ROOT / script, name)
    assert mod._qbo_query is qq.qbo_query


def test_no_other_module_paginates_qbo_by_hand():
    """One definition: a second pagination loop is how this defect was copied."""
    tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.split()
    allowed = {
        "core/qbo_query.py",
        # One fixed page by design: a debugging aid that prints a sample.
        "modules/ar-checker/scripts/debug-qbo-dates.py",
    }
    offenders = [p for p in tracked
                 if p not in allowed and not p.startswith("tests/")
                 and "STARTPOSITION" in (ROOT / p).read_text(errors="ignore")]
    assert offenders == []


def test_purchases_are_fetched_once_for_all_three_cost_types(monkeypatch):
    fq = load_script(ROOT / "modules/om-manager/scripts/fetch-qbo-costs.py",
                     "fetch_qbo_costs_fetch_once_check")
    fq._PURCHASE_CACHE.clear()
    calls = []

    def fake_query(realm_id, access_token, sql):
        calls.append(sql)
        return [{"Id": "1"}]

    monkeypatch.setattr(fq, "_qbo_query", fake_query)
    for _ in range(3):
        assert fq._fetch_purchases("realm", "token", "2021-01-01", "2026-12-01") == [{"Id": "1"}]
    assert len(calls) == 1
    assert "TxnDate >= '2021-01-01'" in calls[0] and "ORDER BY TxnDate" in calls[0]
