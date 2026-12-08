"""The SunWest balance scraper against a copy of the Angular account picker.

Shape captured from the live site 2026-12-02: an ng-select (#selectAccount)
whose options exist only while it is open (appended to <body>), a title in
h2.panel-title and the Available Balance in p.active-class. A side menu covers
the picker on a headless window, so the scraper must not need a pointer click.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tests.support.browser import chromium

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "fetch_sunwest_balances", REPO / "modules/cash-management/scripts/fetch-sunwest-balances.py")
fsb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fsb)

PICKER = """
<div id="menu" style="position:fixed;inset:0;z-index:10;background:#eee">side menu</div>
<h2 class="panel-title">HELIODYNE HOLDINGS LLC (*1111) DDA</h2>
<ng-select><div class="ng-select-container"><input id="selectAccount" role="combobox" readonly></div></ng-select>
<div><p>Available Balance</p><p class="active-class">$51,204.17</p></div>
<script>
 const ACCTS = [["HELIODYNE HOLDINGS LLC (*1111)", "$51,204.17"],
                ["MAPLEWOOD AVE SOLAR LLC (*2222)", "$7,310.42"],
                ["PINE HOLLOW SOLAR LLC (*3333)", "$19,880.05"],
                ["STUCK LLC (*4444)", "$1.00"]];
 const open = () => {
   if (document.querySelector('.ng-dropdown-panel')) return;
   const panel = document.createElement('div'); panel.className = 'ng-dropdown-panel';
   for (const [label, bal] of ACCTS) {
     const o = document.createElement('div'); o.className = 'ng-option'; o.textContent = label;
     o.addEventListener('click', () => {
       panel.remove();
       if (label.startsWith('STUCK')) return;          // the switch never happens
       setTimeout(() => {                              // title first, balance a beat later
         document.querySelector('h2.panel-title').textContent = label + ' DDA';
         setTimeout(() => document.querySelector('p.active-class').textContent = bal, 300);
       }, 200);
     });
     panel.appendChild(o);
   }
   document.body.appendChild(panel);
 };
 document.querySelector('.ng-select-container').addEventListener('mousedown', open);
 document.addEventListener('keydown', e => {
   if (e.key === 'Escape') document.querySelector('.ng-dropdown-panel')?.remove();
 });
</script>
"""


@pytest.fixture
def page(request):
    with chromium(request) as browser:
        ctx = browser.new_context()
        p = ctx.new_page()
        p.set_content(PICKER)
        yield p
        ctx.close()


def test_every_account_is_read_under_its_own_mask(page, monkeypatch):
    monkeypatch.setattr(fsb, "BALANCE_TIMEOUT", 2)
    got = {a["mask"]: a["balance"] for a in fsb.scrape_all_accounts(page)}
    assert got == {"1111": 51204.17, "2222": 7310.42, "3333": 19880.05}


def test_an_account_that_never_shows_is_not_recorded_with_the_previous_balance(page, monkeypatch):
    monkeypatch.setattr(fsb, "BALANCE_TIMEOUT", 2)
    masks = [a["mask"] for a in fsb.scrape_all_accounts(page)]
    assert "4444" not in masks


def test_the_bulletin_banner_no_longer_intercepts_clicks(request):
    """Live 2026-12-02: "bulletin-item ... intercepts pointer events" failed every
    statement click. The hiding must also survive a navigation."""
    from core import bank_otp
    page_html = """
      <app-bulletin-banner><div class="bulletin-item"
         style="position:fixed;inset:0;z-index:99;background:red">Holiday Processing Hours</div>
      </app-bulletin-banner>
      <button id="b" onclick="window.hit=1">Search</button>"""
    with chromium(request) as browser:
        ctx = browser.new_context()
        page = ctx.new_page()
        bank_otp.hide_sunwest_bulletins(page)
        page.goto("data:text/html," + page_html)        # a NEW document after the call
        page.click("#b", timeout=3_000)
        assert page.evaluate("window.hit") == 1
        ctx.close()
