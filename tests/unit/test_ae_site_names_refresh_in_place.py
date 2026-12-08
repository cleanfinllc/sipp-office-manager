"""A site-name refresh must reach every module that imported ``SITE_NAMES``.

``refresh_site_names`` used to REBIND the module global
(``globals()["SITE_NAMES"] = live``). ``cf_report_lib`` does
``from .ae_lib import SITE_NAMES``, which binds the dict object at import, so
it kept the open-source placeholders ("Entity7", "Entity5 Grange") for
the life of the process. Locally a gitignored cache file supplied real names at
import and hid it; Cloud Run has no such file, so from the 2026-08-14 cutover
the CF feed wrote placeholder site names into incident_tracker with no
site_id — duplicate tickets with no vendor to route to.
"""
from __future__ import annotations

import json

import core.providers.monitoring.alsoenergy_client as client
from tests.support.aio import run_coro


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    async def text(self):
        return json.dumps(self._payload)


class _Session:
    def __init__(self, payload):
        self._payload = payload

    def get(self, *a, **k):
        return _Resp(self._payload)


def test_refresh_reaches_a_binding_taken_before_it(monkeypatch, tmp_path):
    from core.providers.monitoring.alsoenergy_client import SITE_NAMES as early

    sid = client.SITE_IDS[0]
    monkeypatch.setattr(client, "_SITES_STORE", str(tmp_path / "cache.json"))

    async def _tok(*a, **k):
        return {"access_token": "t"}

    monkeypatch.setattr(client, "get_or_refresh_token", _tok)
    saved = dict(client.SITE_NAMES)
    saved_ids, saved_real = list(client.SITE_IDS), client._SITE_NAMES_REAL
    try:
        live = run_coro(client.refresh_site_names(
            _Session({"items": [{"siteId": sid, "siteName": "Real Site Name"}]}),
            "u", "p"))
        assert live == {sid: "Real Site Name"}
        assert early is client.SITE_NAMES, "SITE_NAMES was rebound, not mutated"
        assert early[sid] == "Real Site Name"
        assert client.match_site_name_to_id("real site name") == sid
    finally:
        client.SITE_NAMES.clear()
        client.SITE_NAMES.update(saved)
        client.SITE_IDS[:] = saved_ids          # refresh now re-derives SITE_IDS
        client._SITE_NAMES_REAL = saved_real
        client._rebuild_name_map()


def test_cf_report_lib_shares_the_client_dict():
    import importlib
    import sys
    from pathlib import Path

    om = str(Path(__file__).resolve().parents[2] / "modules" / "om-manager")
    if om not in sys.path:
        sys.path.insert(0, om)
    cf = importlib.import_module("lib.cf_report_lib")
    assert cf.SITE_NAMES is client.SITE_NAMES


def test_hourly_cf_path_refreshes_names_itself():
    """The CF fetch must not rely on the alerts path having run first."""
    import inspect

    src = inspect.getsource(client)
    start = src.index("Bin1Hour fetch")
    session_open = src.rfind("async with new_session()", 0, start)
    assert session_open != -1, "the CF path must open its session through new_session()"
    assert "maybe_refresh_site_names" in src[session_open:start]
