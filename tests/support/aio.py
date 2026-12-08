"""Run a coroutine from a synchronous test, whatever the calling thread is doing.

`asyncio.run()` refuses to start when a loop is already running in the calling
thread. pytest-playwright keeps one running for the whole session once any
browser test has run, and `tests/e2e/` collects before `tests/unit/`, so a test
that calls `asyncio.run()` directly passes alone and fails in a whole-suite run
with "asyncio.run() cannot be called from a running event loop" (measured
2026-11-30: ~27 tests). `run_coro` runs the coroutine on a fresh loop in a
worker thread, which never shares a loop with the caller.

This is for tests that drive an async function directly. A test of a
production sync-to-async bridge (`core/providers/monitoring/_bridge.py`,
`core/providers/storage/_graph_base.py::_run`) must drive the bridge itself,
not this helper. `tests/unit/test_no_bare_asyncio_run_in_tests.py` keeps bare
`asyncio.run(` out of the test tree.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
from typing import Any, Awaitable


def run_coro(aw: Awaitable[Any]) -> Any:
    """Run `aw` to completion on a fresh event loop in a worker thread."""
    async def _main():
        return await aw

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, _main()).result()


def run_in_thread(fn, *args, **kwargs) -> Any:
    """Call a SYNC function in a worker thread and return (or raise) its result.

    For production entry points that call `asyncio.run()` themselves — correct
    in a CLI script, which never runs inside a loop — but are driven here from
    a test thread where pytest-playwright's loop may be running. Without this
    the script's own `asyncio.run()` raises, its handler records a degraded
    run, and a test expecting degradation passes for the wrong reason.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(fn, *args, **kwargs).result()
