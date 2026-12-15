"""Opt-in profiling framework (zero overhead unless SIPP_PROFILE=1).

Three entry points:

1. ``profiled("label")`` — context manager around any code block::

       from core.profiling import profiled
       with profiled("warehouse-build"):
           builder.build()

2. ``@profile_function`` — decorator for a whole function (label = qualname).

3. ``init_flask_profiler(app)`` — per-request profiling for the dashboard
   (wired in dashboard/app.py; one .prof per request).

All profiles land in ``logs/profile/`` as .prof files plus a top-15
cumulative-time summary in the structured log. Inspect interactively with::

    snakeviz logs/profile/<file>.prof          # browser flamegraph
    python -m pstats logs/profile/<file>.prof  # stdlib TUI

Enable by exporting SIPP_PROFILE=1 (e.g. ``SIPP_PROFILE: "1"`` on a service in
docker-compose.yml, then ``docker compose up -d``). Never enable in cloud
deployments — profiling multiplies request latency.
"""
from __future__ import annotations

import cProfile
import functools
import io
import os
import pstats
import re
import time
from contextlib import contextmanager
from pathlib import Path

import structlog

log = structlog.get_logger("profiling")

PROFILE_DIR = Path(__file__).resolve().parent.parent / "logs" / "profile"

# cProfile cannot nest — when a profiled() block calls a @profile_function
# function, the inner scope must no-op instead of raising "Another profiling
# tool is already active". Thread-local so concurrent dashboard requests
# (each profiled by werkzeug, not by us) are unaffected.
import threading

_active = threading.local()


def enabled() -> bool:
    return os.environ.get("SIPP_PROFILE", "").strip().lower() in {"1", "true", "yes"}


def _safe(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_") or "profile"


@contextmanager
def profiled(label: str, top: int = 15):
    """Profile the enclosed block when SIPP_PROFILE=1; no-op otherwise."""
    if not enabled() or getattr(_active, "on", False):
        yield
        return
    prof = cProfile.Profile()
    start = time.perf_counter()
    _active.on = True
    prof.enable()
    try:
        yield
    finally:
        prof.disable()
        _active.on = False
        elapsed = time.perf_counter() - start
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        out = PROFILE_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}_{_safe(label)}.prof"
        prof.dump_stats(str(out))
        buf = io.StringIO()
        pstats.Stats(prof, stream=buf).sort_stats("cumulative").print_stats(top)
        log.info("profile: %s — %.3fs → %s\n%s", label, elapsed, out, buf.getvalue())


def profile_function(fn):
    """Decorator form of ``profiled`` — label is the function's qualname."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with profiled(fn.__qualname__):
            return fn(*args, **kwargs)
    return wrapper


def init_flask_profiler(app):
    """Wrap the dashboard WSGI app with per-request profiling when enabled.

    Each request writes ``logs/profile/<elapsed>.<method>.<path>.prof`` and a
    timing line to stderr (werkzeug ProfilerMiddleware behaviour).
    """
    if not enabled():
        return app
    from werkzeug.middleware.profiler import ProfilerMiddleware
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    app.wsgi_app = ProfilerMiddleware(
        app.wsgi_app,
        profile_dir=str(PROFILE_DIR),
        filename_format="{time:.0f}ms.{method}.{path}.prof",
        restrictions=[30],
    )
    log.warning("SIPP_PROFILE=1 — per-request profiling ACTIVE → %s", PROFILE_DIR)
    return app
