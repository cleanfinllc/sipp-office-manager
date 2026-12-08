"""The SolarEdge API key never reaches a log line or an exception.

The v1 API takes the key as a query parameter, so httpx's own error text
("Client error '410 Gone' for url '...?api_key=<key>'") carried it and every
adapter method logged it with logger.exception. Found 2026-11-30 when a
whole-suite run printed both tenant keys. The responses here are real
`httpx.Response` objects bound to the real request URL, so the message is the
one httpx actually produces, not one this test wrote.
"""
from __future__ import annotations

import logging
from datetime import date

import httpx
import pytest

from core.providers.monitoring import solaredge as se
from core.providers.monitoring.errors import ProviderAuthError, ProviderUnavailable

KEY = "TESTKEY0123456789ABCDEFGHIJKLMNO"  # gitleaks:allow — synthetic, not a credential


def _status_get(status):
    def fake_get(url, params=None, headers=None, timeout=None):
        req = httpx.Request("GET", url, params=params)
        assert KEY in str(req.url)          # precondition: the URL does carry it
        return httpx.Response(status, request=req)
    return fake_get


def _network_get(url, params=None, headers=None, timeout=None):
    req = httpx.Request("GET", url, params=params)
    raise httpx.ConnectError(f"boom connecting to {req.url}", request=req)


@pytest.fixture
def adapter():
    return se.SolarEdgeAdapter(api_key=KEY)


@pytest.mark.parametrize("status", [401, 403, 410, 429, 500])
def test_http_error_carries_no_key(monkeypatch, adapter, status):
    monkeypatch.setattr(se.httpx, "get", _status_get(status))
    with pytest.raises((ProviderAuthError, ProviderUnavailable)) as ei:
        adapter._get("/sites/list.json", {"size": 100})
    assert KEY not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__
    assert f"HTTP {status}" in str(ei.value)
    assert isinstance(ei.value, ProviderAuthError) == (status == 401)


def test_network_error_carries_no_key(monkeypatch, adapter):
    monkeypatch.setattr(se.httpx, "get", _network_get)
    with pytest.raises(ProviderUnavailable) as ei:
        adapter._get("/sites/list.json", {"size": 100})
    assert KEY not in str(ei.value)
    assert "***" in str(ei.value)


def test_logged_failures_carry_no_key(monkeypatch, adapter, caplog):
    monkeypatch.setattr(se.httpx, "get", _status_get(410))
    with caplog.at_level(logging.DEBUG):
        assert adapter.list_sites() == []
        adapter.discover_devices("1000001")
        adapter.get_energy_production("1000001", date(2026, 11, 1), date(2026, 11, 7))
    assert caplog.records, "the failures should still be logged"
    assert KEY not in caplog.text          # includes formatted tracebacks
    assert "410" in caplog.text
