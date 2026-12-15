"""Unit tests for the non-blocking browser launcher.

Regression: `webbrowser.open()` on WSL shells out to the Windows browser via
/init interop and waits for it to exit. A QBO re-auth run hung there for the
whole session — it never reached its own "paste the redirect URL" prompt, and
the Intuit auth code expired while the user waited on a script that looked dead.
"""
from __future__ import annotations

import sys
import time
import types

from core.browser import open_url


def _fake_webbrowser(monkeypatch, fn):
    mod = types.ModuleType("webbrowser")
    mod.open = fn
    monkeypatch.setitem(sys.modules, "webbrowser", mod)
    return mod


def test_returns_true_on_successful_launch(monkeypatch):
    _fake_webbrowser(monkeypatch, lambda url: True)
    assert open_url("https://example.com/auth") is True


def test_passes_the_url_through(monkeypatch):
    seen = {}

    def _open(url):
        seen["url"] = url
        return True

    _fake_webbrowser(monkeypatch, _open)
    open_url("https://example.com/auth?code=1")
    assert seen["url"] == "https://example.com/auth?code=1"


def test_does_not_block_when_browser_never_exits(monkeypatch):
    """The WSL failure mode: the launch call itself never returns."""
    _fake_webbrowser(monkeypatch, lambda url: time.sleep(30))

    start = time.monotonic()
    result = open_url("https://example.com/auth", timeout=0.2)
    elapsed = time.monotonic() - start

    assert elapsed < 5, f"open_url blocked for {elapsed:.1f}s"
    assert result is False   # nothing reported back in time


def test_survives_launch_exception(monkeypatch):
    """No browser / no DISPLAY / interop disabled must not raise."""
    def _boom(url):
        raise RuntimeError("no browser")

    _fake_webbrowser(monkeypatch, _boom)
    assert open_url("https://example.com/auth", timeout=1.0) is False


def test_reports_false_when_browser_declines(monkeypatch):
    _fake_webbrowser(monkeypatch, lambda url: False)
    assert open_url("https://example.com/auth") is False


def test_launch_thread_is_daemon(monkeypatch):
    """A hung browser thread must never keep the interpreter alive."""
    import threading

    # Diff against the threads already running, rather than asserting the whole
    # process holds no non-daemon thread. Alone that assertion held; in a
    # whole-suite run Playwright, the psycopg2 pool and the Google client libs
    # have all started non-daemon threads by the time this file executes, and
    # the test failed on threads it never created.
    before = set(threading.enumerate())
    _fake_webbrowser(monkeypatch, lambda url: time.sleep(5))
    open_url("https://example.com/auth", timeout=0.1)

    spawned = [t for t in threading.enumerate() if t not in before]
    assert spawned, "open_url did not launch in a background thread"
    leaked = [t for t in spawned if not t.daemon]
    assert not leaked, f"non-daemon thread leaked: {leaked}"
