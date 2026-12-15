"""Threading support for parallel orchestrator component execution (Gap 3).

Provides a managed ThreadPoolExecutor that the orchestrator uses to run
multiple component checks concurrently, with structured error handling and
clean shutdown.
"""

from __future__ import annotations

import concurrent.futures
import structlog
from dataclasses import dataclass
from typing import Any, Callable

logger = structlog.get_logger(__name__)

MAX_WORKERS = 8  # Cap on parallel component executions


@dataclass
class ThreadResult:
    """Result from a threaded component execution."""

    component_key: str
    success: bool
    result: Any = None
    error: str | None = None


class ThreadManager:
    """Manages concurrent execution of orchestrator components.

    Usage:
        mgr = ThreadManager(max_workers=4)
        mgr.submit("scenario-1", some_fn, arg1, arg2)
        mgr.submit("scenario-2", other_fn)
        results = mgr.collect(timeout=300)
    """

    def __init__(self, max_workers: int = MAX_WORKERS):
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="orchestrator",
        )
        self._futures: dict[str, concurrent.futures.Future] = {}
        self._max_workers = max_workers

    def submit(self, key: str, fn: Callable, *args, **kwargs) -> None:
        """Submit a function for execution with the given component key."""
        future = self._pool.submit(fn, *args, **kwargs)
        self._futures[key] = future

    def collect(self, timeout: float | None = 300.0) -> list[ThreadResult]:
        """Collect all results. Raises on timeout; returns partial results otherwise.

        Args:
            timeout: Max seconds to wait for all futures. None = no limit.

        Returns:
            List of ``ThreadResult`` in submission order.
        """
        results: list[ThreadResult] = []

        # Try to wait for all futures with the given timeout
        done, not_done = concurrent.futures.wait(
            self._futures.values(),
            timeout=timeout,
            return_when=concurrent.futures.ALL_COMPLETED,
        )

        if not_done:
            logger.warning(
                "ThreadManager.collect timeout",
                pending=len(not_done),
                timeout=timeout,
            )
            # Cancel pending futures
            for f in not_done:
                f.cancel()

        for key, future in self._futures.items():
            if future.cancelled():
                results.append(ThreadResult(
                    component_key=key,
                    success=False,
                    error="cancelled (timeout)",
                ))
                continue
            try:
                result = future.result(timeout=0)
                results.append(ThreadResult(
                    component_key=key,
                    success=True,
                    result=result,
                ))
            except concurrent.futures.TimeoutError:
                results.append(ThreadResult(
                    component_key=key,
                    success=False,
                    error="timeout",
                ))
            except Exception as exc:
                logger.exception("ThreadManager component failed", key=key)
                results.append(ThreadResult(
                    component_key=key,
                    success=False,
                    error=f"{type(exc).__name__}: {exc}",
                ))

        self._futures.clear()
        return results

    def shutdown(self, wait: bool = True) -> None:
        """Shut down the executor."""
        self._pool.shutdown(wait=wait)

    @property
    def max_workers(self) -> int:
        return self._max_workers