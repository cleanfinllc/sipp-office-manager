"""The InCorp EMS client must never report a partial calendar as a complete one.

Two failure modes are pinned here because both already happened:

* The Playwright scraper took whatever single page the React app requested and
  called the shortfall "by design", silently dropping 8 of 33 events — four of
  them annual-report deadlines.
* A filing past its due date and still open dropped out of the reminder window
  and went permanently silent.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "modules" / "entity-calendar" / "scripts" / "incorp_api.py"


@pytest.fixture(scope="module")
def api():
    spec = importlib.util.spec_from_file_location("_incorp_api", API)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_incorp_api"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    """Mimics the double-encoded JSON EMS actually returns."""

    def __init__(self, payload, status=200, double_encoded=True):
        self._payload = json.dumps(payload) if double_encoded else payload
        self.status_code = status
        self.text = str(self._payload)
        self.url = "https://ems.incorp.com/api/calendar/page"

        class _Req:
            method = "POST"
        self.request = _Req()

    def json(self):
        return self._payload


def _item(i, completed=None):
    return {"id": i, "dueDate": "2027-01-01T00:00:00", "subject": "Annual Report Due",
            "entityName": f"Entity {i}, LLC (1) [CA-DLLC]", "itemTypeId": 1,
            "dateTimeCompleted": completed}


def test_unwrap_decodes_double_encoded_json(api):
    """resp.json() yields a str for these endpoints — a caller that trusts it
    gets 'string indices must be integers' instead of data."""
    assert api._unwrap(_Resp({"accountId": 500507})) == {"accountId": 500507}
    # Already-decoded bodies must pass through untouched.
    assert api._unwrap(_Resp({"a": 1}, double_encoded=False)) == {"a": 1}


def test_short_read_raises_rather_than_truncating(api, monkeypatch):
    client = api.IncorpClient()
    monkeypatch.setattr(client, "_calendar_page",
                        lambda **kw: {"total": 33, "calendarItems": [_item(i) for i in range(8)]})
    with pytest.raises(api.IncorpError, match="8 of 33"):
        client.calendar_items()


def test_complete_read_is_returned(api, monkeypatch):
    client = api.IncorpClient()
    monkeypatch.setattr(client, "_calendar_page",
                        lambda **kw: {"total": 3, "calendarItems": [_item(i) for i in range(3)]})
    assert len(client.calendar_items()) == 3


def test_paging_fallback_dedupes_by_id(api, monkeypatch):
    """If the server ever caps pageSize, the fallback pages — but its sort is
    not stable across pages, so the same item can appear on two pages. Merging
    by id is what keeps the count honest."""
    client = api.IncorpClient()
    pages = {
        0: [_item(1), _item(2)],
        1: [_item(2), _item(3)],   # id 2 repeats across the boundary
        2: [_item(4)],
    }
    monkeypatch.setattr(client, "_calendar_page",
                        lambda *, include_completed, page_number, page_size:
                            {"total": 4, "calendarItems": pages.get(page_number, [])})
    items = client.calendar_items()
    assert sorted(i["id"] for i in items) == [1, 2, 3, 4]


def test_access_restricted_error_names_the_missing_header(api, monkeypatch):
    """HTTP 500 'Access restricted.' means the ems-account-id header is absent —
    the message must say so rather than read as a server fault."""
    client = api.IncorpClient()
    monkeypatch.setattr(client._s, "post",
                        lambda *a, **k: _Resp({"message": "Access restricted.",
                                               "status": "error"}, status=500))
    with pytest.raises(api.IncorpError, match="ems-account-id"):
        client.calendar_items()


def test_login_rejects_a_200_that_sets_no_cookie(api, monkeypatch):
    """EMS answers 200 on a bad password. Letting that through would produce an
    empty calendar and a green '0 events' run."""
    client = api.IncorpClient()
    monkeypatch.setattr(client._s, "post", lambda *a, **k: _Resp({}, status=200))
    with pytest.raises(api.IncorpError, match="no .AspNetCore.Cookies cookie"):
        client.login("u", "p")


def test_no_browser_dependency(api):
    """The whole point: this path must not import Playwright.

    Matches imports rather than the word — the module docstring explains the
    Playwright history it replaced, and that prose should stay.
    """
    import re
    src = API.read_text()
    assert not re.search(r"^\s*(import|from)\s+playwright", src, re.M | re.I)
    assert not hasattr(api, "sync_playwright")
