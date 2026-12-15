"""Captured agent output must not carry terminal colour codes.

The dashboard runs agents with ``capture_output=True`` and renders the result
into a ``<pre>``. structlog's ConsoleRenderer defaults to ``colors=True``
*unconditionally* (26.x) — it does not check for a TTY — so every captured line
arrived wrapped in SGR escapes. The AP Tools page showed its whole output box as
``\x1b[2m\x1b[32m\x1b[1minfo\x1b[0m ...``, and the same text was stored on the
run record and fed to the supervisor LLM.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SAMPLE = ("\x1b[2m2026-08-05T05:00:23\x1b[0m [\x1b[32m\x1b[1minfo     \x1b[0m] "
          "\x1b[1mFiling approved invoice 118\x1b[0m")


def test_strip_ansi_removes_sgr_sequences():
    from core.logging_config import strip_ansi
    out = strip_ansi(SAMPLE)
    assert "\x1b" not in out
    assert "Filing approved invoice 118" in out


def test_strip_ansi_tolerates_none_and_empty():
    from core.logging_config import strip_ansi
    assert strip_ansi("") == ""
    assert strip_ansi(None) == ""


def test_colours_are_off_when_stdout_is_not_a_terminal():
    """The real check — a piped child process must emit clean text.

    Runs in a subprocess because it is the actual pipe that matters; asserting
    on `_want_colors()` in-process would only test the helper, not the renderer
    that consumes it.
    """
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from core.logging_config import configure_logging\n"
        "configure_logging()\n"
        "import structlog; structlog.get_logger('t').info('hello world')\n"
    ) % str(ROOT)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                       text=True, timeout=90, cwd=str(ROOT))
    combined = r.stdout + r.stderr
    assert "hello world" in combined, combined
    assert "\x1b[" not in combined, (
        "piped log output still contains ANSI escapes — the dashboard renders "
        f"this verbatim into a <pre>: {combined!r}"
    )


def test_force_color_still_works():
    """Opt-in colour for a developer tailing container logs."""
    import os
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from core.logging_config import configure_logging\n"
        "configure_logging()\n"
        "import structlog; structlog.get_logger('t').info('hi')\n"
    ) % str(ROOT)
    env = dict(os.environ, FORCE_COLOR="1")
    env.pop("NO_COLOR", None)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                       text=True, timeout=90, cwd=str(ROOT), env=env)
    assert "\x1b[" in (r.stdout + r.stderr)


def test_dashboard_strips_before_display_and_storage():
    """Belt-and-braces: a stale image or a third-party library can still colour
    its output, and the dashboard shows whatever the child wrote."""
    # _stream_local moved to dashboard/state.py in the A1 extraction.
    app = (ROOT / "dashboard" / "state.py").read_text()
    assert re.search(r"strip_ansi\(line\)", app), (
        "_stream_local must strip ANSI as it reads the subprocess — this one "
        "call cleans the run popup, runs.stdout, and the supervisor's input"
    )
    ap = (ROOT / "dashboard" / "blueprints" / "ap.py").read_text()
    assert ap.count("strip_ansi(result.stdout") == 2, (
        "both AP subprocess-capture sites must strip ANSI before returning "
        "output to the browser"
    )
