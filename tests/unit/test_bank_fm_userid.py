"""F&M (Myriad): the userId the viewer page embeds wins over bank-config.json,
and a PDF fetch falls back to the portal's desktop URL form.

Measured 2026-10-21, one day after the SubType ids were re-issued (PR #202):
config carried myriad_userid 700188, the page served ``var hfUserId =
"700241"``, the config value overrode the page's, and every DownloadHandler
GET for 7 accounts x 9 months answered a non-PDF — 63 "PDF download failed"
rows with the real reason only on the terminal.
"""
from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
       / "download-statements.py")


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_fm_userid")


def test_the_pages_userid_wins_over_a_stale_config_value(ds, capsys):
    assert ds._fm_pick_userid("700188", "700241") == ("700241", "page")
    out = capsys.readouterr().out
    assert "stale" in out and "700188" in out and "700241" in out


def test_config_is_the_fallback_when_the_page_exposes_none(ds, capsys):
    assert ds._fm_pick_userid("700188", "") == ("700188", "config")
    assert ds._fm_pick_userid("700188", None) == ("700188", "config")
    assert "stale" not in capsys.readouterr().out


def test_placeholders_count_as_no_config(ds):
    assert ds._fm_pick_userid("CHANGE_ME", "700241") == ("700241", "page")
    assert ds._fm_pick_userid("CHANGE_ME", "") == ("", "none")
    assert ds._fm_pick_userid("", "") == ("", "none")


def test_agreeing_sources_print_no_warning(ds, capsys):
    assert ds._fm_pick_userid("700241", "700241") == ("700241", "page")
    assert "stale" not in capsys.readouterr().out


def test_session_discovery_reads_the_hfUserId_the_page_embeds():
    src = SRC.read_text(encoding="utf-8")
    # window global first, then the literal `var hfUserId = "…"` in the HTML.
    assert "'hfUserId'" in src
    assert "hfUserId\\\\s*=\\\\s*" in src


def test_the_account_loop_uses_the_helper_and_no_longer_overrides_the_page():
    src = SRC.read_text(encoding="utf-8")
    assert 'session["userid"], uid_source = _fm_pick_userid(' in src
    assert 'session["userid"] = cfg_userid' not in src
    assert "(stable; never changes)" not in src


def _fake_urlopen(responses: dict, seen: list):
    """responses: substring-of-url -> bytes. Records every URL in order."""
    @contextlib.contextmanager
    def _open(req, timeout=None):
        url = req.full_url
        seen.append(url)
        body = next(v for k, v in responses.items() if k in url)

        class _R:
            def read(self):
                return body
        yield _R()
    return _open


def test_download_falls_back_to_the_desktop_form_when_the_userid_form_is_not_a_pdf(
        ds, tmp_path, monkeypatch, capsys):
    import urllib.request
    seen: list = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen({
        "userid=": b"<html>Session error</html>",
        "docid=777": b"%PDF-1.4 fake",
    }, seen))
    session = {"cookies": {"ASP.NET_SessionId": "abc"}, "userid": "700188"}
    dest = ds._fm_download_pdf(session, 777, tmp_path, "FM_1_01_2026.pdf")
    assert dest is not None and dest.read_bytes().startswith(b"%PDF")
    assert len(seen) == 2
    assert "mobile=true" in seen[0] and "userid=700188" in seen[0]
    assert seen[1].endswith("DownloadHandler.ashx?docid=777")
    out = capsys.readouterr().out
    assert "not a PDF (mobile form" in out and "Session error" in out


def test_download_with_a_good_userid_takes_one_request(ds, tmp_path, monkeypatch):
    import urllib.request
    seen: list = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen({
        "docid=": b"%PDF-1.4 fake"}, seen))
    session = {"cookies": {}, "userid": "700241"}
    assert ds._fm_download_pdf(session, 5, tmp_path, "x.pdf") is not None
    assert len(seen) == 1 and "userid=700241" in seen[0]


def test_download_without_any_userid_uses_the_desktop_form_only(ds, tmp_path, monkeypatch):
    import urllib.request
    seen: list = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen({
        "docid=": b"%PDF-1.4 fake"}, seen))
    assert ds._fm_download_pdf({"cookies": {}, "userid": ""}, 5, tmp_path, "x.pdf") is not None
    assert len(seen) == 1 and "userid" not in seen[0]


def test_download_returns_none_when_no_form_yields_a_pdf(ds, tmp_path, monkeypatch, capsys):
    import urllib.request
    seen: list = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen({
        "docid=": b"<html>nope</html>"}, seen))
    assert ds._fm_download_pdf({"cookies": {}, "userid": "1"}, 5, tmp_path, "x.pdf") is None
    assert len(seen) == 2
    assert "desktop form" in capsys.readouterr().out
