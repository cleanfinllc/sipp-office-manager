"""Liveness: the loop records itself, detects its own stalls, and keeps its
browser session alive.

Born from the 2026-08-19 session: the browser's bearer token expired ~49
minutes into a 3.5-hour run, the SPA bounced to the login card, and the loop
spent 2.6 hours photographing a login form while reporting "no telemetry
correlation" — 21/21 yellow for the wrong reason. Separately, the only durable
record of that session existed because the launch command happened to redirect
stdout, and the F-2 hang before it was found by a human reading a stalled log.

Pinned here:
- SessionLog writes one JSONL event per step, unconditionally, under artifacts/
- Heartbeat reports progress, raises a stall once, and exits 3 at the kill bound
- _ensure_browser_session re-mints an expiring token / recovers a login bounce
- a login page in browser evidence is a RED auth_session_lost, not remediable
- the page's own /api/ traffic is captured as evidence (ground truth for
  no_correlation triage)

Pure unit tests: fakes only — no gcloud, no network, no Playwright.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.autonomous.orchestrator import loop as loop_mod  # noqa: E402
from tests.autonomous.orchestrator import session_ctx as session_ctx_mod  # noqa: E402
from tests.autonomous.orchestrator.evidence import collect_browser_evidence  # noqa: E402
from tests.autonomous.orchestrator.model import SessionContext  # noqa: E402
from tests.autonomous.orchestrator.session_log import Heartbeat, SessionLog  # noqa: E402
from tests.autonomous.orchestrator.verdict import review_browser_evidence  # noqa: E402


def _ctx(**kw) -> SessionContext:
    return SessionContext(session_id="auto-test", stack="acme", **kw)


# ── SessionLog ────────────────────────────────────────────────────────────────

def test_session_log_writes_one_json_line_per_event(tmp_path):
    slog = SessionLog(tmp_path)
    slog.event("pass_start", loop=1)
    slog.event("attempt", scenario="s", verdict="green")
    lines = [json.loads(x) for x in slog.path.read_text().splitlines()]
    assert [e["kind"] for e in lines] == ["pass_start", "attempt"]
    assert lines[0]["loop"] == 1
    assert lines[1]["verdict"] == "green"
    assert all("ts" in e for e in lines)


def test_session_log_failure_never_raises(tmp_path, monkeypatch):
    """The log exists to survive crashes; it must never cause one."""
    slog = SessionLog(tmp_path)
    monkeypatch.setattr("builtins.open",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    slog.event("attempt", scenario="s")  # must not raise


# ── Heartbeat / watchdog ─────────────────────────────────────────────────────
# _tick() is driven directly — deterministic, no thread timing in the asserts.

def test_heartbeat_reports_position_and_stall_once(tmp_path):
    slog = SessionLog(tmp_path)
    hb = Heartbeat(session_log=slog, stall_seconds=0.0, kill_seconds=10_000)
    hb.update(loop=1, component="finance-dscr (9/21)")
    hb._tick()   # idle >= 0.0 → stall fires
    hb._tick()   # already reported → no second stall event
    kinds = [json.loads(x)["kind"] for x in slog.path.read_text().splitlines()]
    assert kinds.count("watchdog_stall") == 1
    stall = next(json.loads(x) for x in slog.path.read_text().splitlines()
                 if json.loads(x)["kind"] == "watchdog_stall")
    assert stall["component"] == "finance-dscr (9/21)"


def test_heartbeat_progress_resets_the_stall(tmp_path):
    slog = SessionLog(tmp_path)
    hb = Heartbeat(session_log=slog, stall_seconds=0.0, kill_seconds=10_000)
    hb.update(loop=1)
    hb._tick()
    hb.update(loop=1, attempt=2)  # progress → stall latch clears
    hb._tick()
    kinds = [json.loads(x)["kind"] for x in slog.path.read_text().splitlines()]
    assert kinds.count("watchdog_stall") == 2


def test_watchdog_kill_exits_3(tmp_path):
    exits: list[int] = []
    hb = Heartbeat(session_log=SessionLog(tmp_path),
                   stall_seconds=0.0, kill_seconds=0.0,
                   _exit=exits.append)
    hb.update(loop=2, component="x")
    hb._tick()
    assert exits == [3]


def test_healthy_heartbeat_neither_stalls_nor_kills(tmp_path):
    slog = SessionLog(tmp_path)
    hb = Heartbeat(session_log=slog, stall_seconds=10_000, kill_seconds=20_000,
                   _exit=lambda code: pytest.fail("must not exit"))
    hb.update(loop=1, component="c")
    hb._tick()
    kinds = [json.loads(x)["kind"] for x in slog.path.read_text().splitlines()]
    assert kinds == ["heartbeat"]


# ── Browser session keep-alive ───────────────────────────────────────────────

class FakeBrowser:
    def __init__(self, login_page: bool = False):
        self._login_page = login_page
        self.refreshed: list[str] = []
        self.splash_dismissed = 0

    def is_login_page(self) -> bool:
        return self._login_page

    def refresh_token(self, token: str) -> None:
        self.refreshed.append(token)
        self._login_page = False

    def dismiss_splash(self) -> None:
        self.splash_dismissed += 1


def test_expiring_token_is_reminted_and_pushed_to_the_browser(monkeypatch):
    monkeypatch.setattr(session_ctx_mod, "needs_refresh",
                        lambda token, threshold_seconds=300: True)
    monkeypatch.setattr(session_ctx_mod, "mint_token",
                        lambda stack: ("fresh-token", "2099-01-01T00:00:00+00:00"))
    ctx = _ctx(token="stale-token")
    browser = FakeBrowser()
    loop_mod._ensure_browser_session(ctx, browser)
    assert browser.refreshed == ["fresh-token"]
    assert browser.splash_dismissed == 1
    assert ctx.token == "fresh-token"


def test_login_bounce_is_recovered_even_with_a_valid_token(monkeypatch):
    """Server-side session loss is independent of token expiry."""
    monkeypatch.setattr(session_ctx_mod, "needs_refresh",
                        lambda token, threshold_seconds=300: False)
    monkeypatch.setattr(session_ctx_mod, "mint_token",
                        lambda stack: ("fresh-token", ""))
    browser = FakeBrowser(login_page=True)
    loop_mod._ensure_browser_session(_ctx(token="valid"), browser)
    assert browser.refreshed == ["fresh-token"]


def test_healthy_session_is_left_alone(monkeypatch):
    monkeypatch.setattr(session_ctx_mod, "needs_refresh",
                        lambda token, threshold_seconds=300: False)
    monkeypatch.setattr(session_ctx_mod, "mint_token",
                        lambda stack: pytest.fail("must not mint"))
    browser = FakeBrowser(login_page=False)
    loop_mod._ensure_browser_session(_ctx(token="valid"), browser)
    assert browser.refreshed == []


def test_offline_run_with_no_token_never_mints(monkeypatch):
    """Fake-browser unit runs must not grow a gcloud call per attempt."""
    monkeypatch.setattr(session_ctx_mod, "mint_token",
                        lambda stack: pytest.fail("must not mint"))
    loop_mod._ensure_browser_session(_ctx(token=""), FakeBrowser())


def test_failed_refresh_is_loud_but_not_fatal(monkeypatch, tmp_path):
    monkeypatch.setattr(session_ctx_mod, "needs_refresh",
                        lambda token, threshold_seconds=300: True)
    monkeypatch.setattr(session_ctx_mod, "mint_token",
                        lambda stack: (_ for _ in ()).throw(RuntimeError("gcloud down")))
    slog = SessionLog(tmp_path)
    ctx = _ctx(token="stale", session_log=slog)
    loop_mod._ensure_browser_session(ctx, FakeBrowser())  # must not raise
    kinds = [json.loads(x)["kind"] for x in slog.path.read_text().splitlines()]
    assert "session_refresh_failed" in kinds


# ── Auth loss is a named verdict, not telemetry noise ────────────────────────

def test_login_page_evidence_is_red_and_not_remediable():
    v = review_browser_evidence({"login_page": True})
    assert v.is_red
    assert v.remediable is False
    assert v.findings[0]["type"] == "auth_session_lost"


def test_dashboard_page_stays_on_the_normal_rules():
    v = review_browser_evidence({"login_page": False})
    assert v.color == "green"


# ── The page's own API traffic is captured as evidence ───────────────────────

class EvidenceBrowser:
    page_errors: list = []
    console_errors: list = []
    failed_responses: list = []
    api_responses = [{"url": "https://d/api/storage/sizing", "status": 200,
                      "request_method": "POST"}]

    def navigate_to_tab(self, data_tab):
        return True

    def screenshot(self, path):
        return None

    def is_login_page(self):
        return False

    def clear_errors(self):
        pass


def test_browser_evidence_carries_the_pages_api_calls(tmp_path):
    ev = collect_browser_evidence(EvidenceBrowser(), tab="storage",
                                  artifacts_dir=tmp_path, scenario_id="s")
    assert ev["api_responses"] == EvidenceBrowser.api_responses
    assert ev["login_page"] is False
