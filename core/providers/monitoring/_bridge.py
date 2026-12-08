"""Sync-over-async bridge for monitoring drivers.

The AlsoEnergy client (``alsoenergy_client``) is async aiohttp; the
``MonitoringProvider`` surface is synchronous. This is the same bridge shape
as ``core/providers/storage/_graph_base.py`` and exists for the same two
reasons learned there from real failures:

**One loop, never closed.** ``asyncio.run(coro)`` per call creates and closes
a fresh loop each time. A persistent aiohttp ``ClientSession``'s connection
pool binds to whichever loop first used it, so the second call dies with
``RuntimeError: Event loop is closed`` (Graph defect #3 — found live, never by
a mocked test).

**Its own daemon thread.** ``run_until_complete`` on the calling thread cannot
start while that thread already has a running loop (pytest-playwright keeps
one alive for the whole session). Owning the thread makes the bridge
independent of the caller's thread.

The one refused case is re-entry from the bridge's OWN loop — the only case
that deadlocks.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any

_LOOP: Any = None
_LOOP_THREAD: Any = None
_LOOP_LOCK = threading.Lock()


def _bridge_loop() -> Any:
    """The one event loop every monitoring-driver call runs on."""
    global _LOOP, _LOOP_THREAD
    with _LOOP_LOCK:
        if _LOOP is None or _LOOP.is_closed():
            _LOOP = asyncio.new_event_loop()
            _LOOP_THREAD = threading.Thread(
                target=_serve_bridge_loop, args=(_LOOP,),
                name="monitoring-bridge-loop", daemon=True)
            _LOOP_THREAD.start()
        return _LOOP


def _serve_bridge_loop(loop: Any) -> None:
    """Run the bridge loop forever on its own thread."""
    asyncio.set_event_loop(loop)
    loop.run_forever()


def run_sync(coro: Any) -> Any:
    """Execute an async driver coroutine and return its result.

    Callable from plain sync code, worker threads, or threads that already
    carry an unrelated running loop. Refuses only re-entry from the bridge's
    own loop, which would deadlock.
    """
    loop = _bridge_loop()
    if threading.current_thread() is _LOOP_THREAD:
        coro.close()             # don't leave an un-awaited coroutine warning
        raise RuntimeError(
            "This sync MonitoringProvider call was made from inside the "
            "monitoring bridge's own event loop, which would deadlock: it "
            "submits to that loop and blocks waiting for it. Await the "
            "driver coroutine directly instead of going through run_sync().")
    return asyncio.run_coroutine_threadsafe(coro, loop).result()
