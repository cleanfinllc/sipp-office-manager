"""One Chromium launch for the self-contained browser tests.

pytest-playwright's session-scoped `playwright` fixture keeps a sync driver,
and the asyncio loop under it, running in the main thread from the first test
that uses it until the session ends. A file that then opens its OWN
`sync_playwright()` is refused: "It looks like you are using Playwright Sync
API inside the asyncio loop." Four files did, so each passed alone and errored
in a whole `tests/e2e` run (2026-11-30). Reuse the session driver when the
plugin is loaded; open one only when it is not — CLAUDE.md's Docker recipe
runs these files with plain `playwright` and `--noconftest`.
"""
from __future__ import annotations

import contextlib

import pytest


@contextlib.contextmanager
def chromium(request):
    """Yield a headless Chromium; skip with the reason when it cannot launch."""
    try:
        pw_cm = contextlib.nullcontext(request.getfixturevalue("playwright"))
    except pytest.FixtureLookupError:
        from playwright.sync_api import sync_playwright
        pw_cm = sync_playwright()
    with pw_cm as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as exc:  # a host without Chromium's system libraries
            lines = str(exc).splitlines() or [repr(exc)]
            first = next((ln for ln in lines if "error while loading" in ln), lines[0])
            pytest.skip(f"chromium cannot launch here: {first.strip()[:160]} — run in "
                        "mcr.microsoft.com/playwright/python (see CLAUDE.md → Testing)")
        try:
            yield browser
        finally:
            browser.close()
