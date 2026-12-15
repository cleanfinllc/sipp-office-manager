"""Capital & Finance -> DSCR / Covenants: a row with no DSCR is not "OK".

``dscr_results`` stores ``dscr = NULL`` when the month could not be assessed
(NO DEBT SERVICE SCHEDULED). With a covenant configured the table fell through
breach -> under-1.0x -> ``hasCov ? 'OK'`` and printed OK next to a dash.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _dscr_row_js() -> str:
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    start = html.index("fetch(withPortfolio('/api/finance/dscr'))")
    return html[start:html.index("</tr>'; }).join('')", start)]


def test_null_dscr_is_checked_before_the_ok_branch():
    js = _dscr_row_js()
    null_check = js.index("var unassessed=r.dscr==null")
    status = js.index("var status=")
    ok = js.index("hasCov?'OK'")
    assert null_check < status < ok
    # the status expression STARTS from the null check, so no later branch
    # (breach, indicative, OK) can label an unmeasured row
    assert "var status=unassessed?'Unassessed':(" in js


def test_unassessed_is_neutral_not_red_or_yellow():
    js = _dscr_row_js()
    assert "var statusCls=unassessed?'':(" in js
    assert "status==='Unassessed'?'font-weight:600;color:#94a3b8'" in js
