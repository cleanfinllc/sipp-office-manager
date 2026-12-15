"""F&M (Myriad): the SubType discovered from the portal's #AccountList wins over
bank-config.json. Measured 2026-10-21: config carried 800435/800526…, the
portal served 800650/800684…, and the stale ids returned "0 statements
available" for every account and month, with no error.
"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_fm_subtype")


def test_the_portals_subtype_wins_over_a_stale_config_value(ds, capsys):
    acct = {"acct": "5550001333", "myriad_subtype": "800526"}
    assert ds._fm_pick_subtype(acct, {"1333": "800684"}) == ("800684", "dropdown")
    out = capsys.readouterr().out
    assert "stale" in out and "800526" in out and "800684" in out


def test_config_is_the_fallback_when_the_dropdown_lacks_the_account(ds):
    acct = {"acct": "5550001333", "myriad_subtype": "800526"}
    assert ds._fm_pick_subtype(acct, {"1222": "800650"}) == ("800526", "config")


def test_fill_in_placeholder_counts_as_no_config(ds):
    acct = {"acct": "5550001333", "myriad_subtype": "FILL_IN"}
    assert ds._fm_pick_subtype(acct, {"1333": "800684"}) == ("800684", "dropdown")
    with pytest.raises(RuntimeError, match="myriad_subtype not found"):
        ds._fm_pick_subtype(acct, {})


def test_agreeing_sources_print_no_warning(ds, capsys):
    assert ds._fm_pick_subtype({"acct": "5550001111", "myriad_subtype": "800652"}, {"1111": "800652"}) == ("800652", "dropdown")
    assert "stale" not in capsys.readouterr().out


def test_the_account_loop_uses_the_helper():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
           / "download-statements.py").read_text(encoding="utf-8")
    assert "subtype, source = _fm_pick_subtype(acct, dropdown_subtypes)" in src
    assert "# 1. Try bank-config.json first" not in src
