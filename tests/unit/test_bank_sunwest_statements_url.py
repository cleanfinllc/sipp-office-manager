"""SunWest: the per-account 'reset to the clean statements page' must target the
page the nav actually landed on, never a path rebuilt from the login URL.

Measured 2026-10-20: the portal's statements page is /smallbusiness/app/statements;
the script rebuilt /smallbusiness/statements from the login URL, compared it to
the live URL, navigated to the stale path, and the portal redirected to
/app/dashboard — six accounts, six captures, all on the dashboard, every
dropdown "not found".
"""
from __future__ import annotations

import re

import pytest

LOGIN = "https://sunwest.olbanking.com/smallbusiness/auth"


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_sunwest_url")


def test_the_landed_page_wins_over_any_derivation(ds):
    landed = "https://sunwest.olbanking.com/smallbusiness/app/statements"
    assert ds._sw_statements_url(landed, LOGIN) == landed


def test_the_overlay_hash_is_stripped_from_the_landed_url(ds):
    landed = "https://sunwest.olbanking.com/smallbusiness/app/statements#false"
    assert ds._sw_statements_url(landed, LOGIN) == "https://sunwest.olbanking.com/smallbusiness/app/statements"


def test_fallback_is_the_current_known_path_not_a_login_rewrite(ds):
    got = ds._sw_statements_url(None, LOGIN)
    assert got == "https://sunwest.olbanking.com/smallbusiness/app/statements"
    assert got != LOGIN.replace("/smallbusiness/auth", "/smallbusiness/statements"), \
        "the string-replacement derivation is the defect"


def test_a_dashboard_url_is_not_mistaken_for_the_statements_page(ds):
    assert ds._sw_statements_url("https://sunwest.olbanking.com/smallbusiness/app/dashboard", LOGIN) \
        == "https://sunwest.olbanking.com/smallbusiness/app/statements"


def test_on_statements_page_ignores_hash_and_trailing_slash(ds):
    s = "https://sunwest.olbanking.com/smallbusiness/app/statements"
    assert ds._sw_on_statements_page(s + "#false", s)
    assert ds._sw_on_statements_page(s + "/", s)
    assert not ds._sw_on_statements_page("https://sunwest.olbanking.com/smallbusiness/app/dashboard", s)


def test_download_sunwest_no_longer_rewrites_the_login_url():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
           / "download-statements.py").read_text(encoding="utf-8")
    assert not re.search(r'login_url"?\]?\.replace\(\s*"/smallbusiness/auth"', src), \
        "the statements URL must come from the landed page, not a login-URL rewrite"
    assert "_sw_statements_url(page.url" in src
