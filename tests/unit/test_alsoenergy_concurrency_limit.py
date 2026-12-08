"""AlsoEnergy caps concurrent requests per account (HTTP 429 "You have 16
concurrent requests, limit is 12", first seen 2026-11-13). The client fired all
27 sites at once on a pool of 30, so every daily O&M run lost ~11 sites' alerts
and ~15 sites' capacity factor. These tests run a REAL aiohttp server that
enforces the same rule, so they exercise the real connector and middleware."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from aiohttp import web

from core.providers.monitoring import alsoenergy_client as ae
from tests.support.aio import run_coro

ROOT = Path(__file__).resolve().parents[2]
SERVER_LIMIT = 12


def _limited_app(state: dict) -> web.Application:
    async def handler(request):
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        try:
            if state["in_flight"] > SERVER_LIMIT or state["refuse_next"] > 0:
                state["refuse_next"] = max(0, state["refuse_next"] - 1)
                state["refused"] += 1
                return web.Response(status=429, text=(
                    f"Concurrent request limit exceeded. You have {state['in_flight']} "
                    f"concurrent requests, limit is {SERVER_LIMIT}."))
            await asyncio.sleep(0.05)
            return web.json_response({"ok": True})
        finally:
            state["in_flight"] -= 1
    app = web.Application()
    app.router.add_get("/sites/{sid}", handler)
    return app


async def _gather_27(state: dict) -> list[int]:
    runner = web.AppRunner(_limited_app(state))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with ae.new_session() as session:
            async def one(sid):
                async with session.get(f"http://127.0.0.1:{port}/sites/{sid}") as r:
                    return r.status
            return await asyncio.gather(*(one(s) for s in range(27)))
    finally:
        await runner.cleanup()


def _state(refuse_next=0):
    return {"in_flight": 0, "peak": 0, "refused": 0, "refuse_next": refuse_next}


def test_a_27_site_gather_stays_under_the_account_limit():
    state = _state()
    statuses = run_coro(_gather_27(state))
    assert statuses == [200] * 27
    assert state["peak"] <= ae.MAX_CONNECTIONS < SERVER_LIMIT
    assert state["refused"] == 0


def test_a_429_is_retried_until_it_succeeds(monkeypatch):
    monkeypatch.setattr(ae, "_retry_delay", lambda retry_after, attempt: 0.01)
    state = _state(refuse_next=5)  # another consumer briefly holds the slots
    statuses = run_coro(_gather_27(state))
    assert statuses == [200] * 27
    assert state["refused"] == 5


def test_a_persistent_429_is_returned_not_hidden(monkeypatch):
    """After the retries the caller sees the 429 and reports the site as not
    polled — a refusal must never read as 'no alerts'."""
    monkeypatch.setattr(ae, "_retry_delay", lambda retry_after, attempt: 0.0)
    state = _state(refuse_next=10_000)
    statuses = run_coro(_gather_27(state))
    assert set(statuses) == {429}
    assert state["refused"] == 27 * (ae.RATE_LIMIT_RETRIES + 1)


def test_retry_delay_honours_retry_after_and_caps_it():
    assert ae._retry_delay("3", 0) == 3.0
    assert ae._retry_delay("9999", 0) == ae._RETRY_DELAY_CAP_S
    for attempt in range(6):
        d = ae._retry_delay(None, attempt)
        assert 0 < d <= ae._RETRY_DELAY_CAP_S * 1.25
    assert ae._retry_delay("soon", 0) > 0


def test_every_alsoenergy_session_comes_from_the_one_factory():
    """Each call site used to build its own connector with the old limit, so a
    cap set in one place would be bypassed by the others."""
    for rel in ("core/providers/monitoring/alsoenergy_client.py",
                "core/providers/monitoring/alsoenergy.py"):
        src = (ROOT / rel).read_text()
        factory = src.split("def new_session", 1)[-1].split("\ndef ", 1)[0] if "def new_session" in src else ""
        rest = src.replace(factory, "")
        assert not re.search(r"aiohttp\.(ClientSession|TCPConnector)\(", rest), rel
