"""The browser must actually visit a scenario's tab before its evidence counts.

Measured live 2026-08-18: across a full 21-scenario pass, only the two
scenarios checking ``/api/stats`` (the Overview landing page's own load call)
ever showed green. Every other scenario — checking a DIFFERENT API path —
failed identically with "1 telemetry finding(s) | No browser errors
detected", because two independent bugs stacked:

  1. ``collect_browser_evidence()`` received a ``tab`` argument and never
     used it — the browser sat on the landing page for all 21 scenarios in
     a pass.
  2. Even called correctly, ``navigate_to_tab()``'s selector
     (``nav a:has-text(...)``) could never match the real DOM — dashboard
     nav items are ``<button data-tab="...">``, not anchor tags.
  3. (A third, separate bug, pinned in test_telemetry_quota_handling.py's
     sibling concerns): ``exercise()`` searched Cloud Logging for the
     resulting request BEFORE the browser action that would produce it.

This file pins the fix for (1) and (2); ordering (3) is pinned in
test_orchestrator_decision.py-adjacent loop tests below.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.autonomous.orchestrator import evidence as evidence_mod  # noqa: E402
from tests.autonomous.orchestrator import loop as loop_mod  # noqa: E402
from tests.autonomous.orchestrator.model import Component, SessionContext  # noqa: E402


# ── browser.py::navigate_to_tab — selector correctness ───────────────────────

class _FakeLocator:
    def __init__(self, selector: str, visible: bool = True):
        self.selector = selector
        self._visible = visible
        self.clicked = False

    def is_visible(self, timeout=None):
        return self._visible

    def click(self):
        self.clicked = True


class _FakePage:
    def __init__(self, visible: bool = True):
        self._visible = visible
        self.locators: list[_FakeLocator] = []
        self.waited = False

    def locator(self, selector: str):
        loc = _FakeLocator(selector, visible=self._visible)
        self.locators.append(loc)
        return loc

    def wait_for_timeout(self, ms):
        self.waited = True


def _browser_with_page(visible: bool = True):
    from tests.autonomous.orchestrator.browser import OrchestratorBrowser
    b = OrchestratorBrowser()
    b._page = _FakePage(visible=visible)
    return b


def test_navigate_to_tab_uses_the_real_data_tab_attribute():
    """The old selector (nav a:has-text) can never match a <button
    data-tab="..."> — this is the attribute the dashboard's own JS uses."""
    b = _browser_with_page(visible=True)
    ok = b.navigate_to_tab("ap-tools")
    assert ok is True
    assert b._page.locators[0].selector == '[data-tab="ap-tools"]'
    assert b._page.locators[0].clicked is True
    assert b._page.waited is True


def test_navigate_to_tab_returns_false_when_not_visible():
    """RBAC-hidden or unknown tabs must be reported, not silently swallowed —
    the caller (evidence.py) records this in `navigated_to`."""
    b = _browser_with_page(visible=False)
    assert b.navigate_to_tab("admin") is False


def test_navigate_to_tab_never_raises_on_a_broken_page():
    b = _browser_with_page(visible=True)

    def _boom(*a, **k):
        raise RuntimeError("detached frame")
    b._page.locator = _boom
    assert b.navigate_to_tab("finance") is False   # degrades, does not raise


def test_navigate_to_tab_without_a_started_browser_raises():
    from tests.autonomous.orchestrator.browser import OrchestratorBrowser
    with pytest.raises(RuntimeError):
        OrchestratorBrowser().navigate_to_tab("admin")


# ── evidence.py — the scenario-tab -> data-tab mapping ───────────────────────

class _FakeBrowser:
    def __init__(self, visible: bool = True):
        self.calls: list[str] = []
        self._visible = visible
        self.page_errors = []
        self.console_errors = []
        self.failed_responses = []
        self.cleared = False

    def navigate_to_tab(self, data_tab: str) -> bool:
        self.calls.append(data_tab)
        return self._visible

    def screenshot(self, path):
        return path

    def clear_errors(self):
        self.cleared = True


@pytest.mark.parametrize("scenario_tab,expected_data_tab", [
    ("admin", "admin"),
    ("ap", "ap-tools"),          # the one non-trivial rename
    ("finance", "finance"),
    ("om-console", "om-console"),
    ("om-field", "om-field"),
    ("overview", "overview"),
    ("storage", "storage"),
])
def test_known_tabs_navigate_to_the_correct_data_tab(tmp_path, scenario_tab, expected_data_tab):
    fb = _FakeBrowser()
    evidence_mod.collect_browser_evidence(fb, scenario_tab, tmp_path, "some-scenario")
    assert fb.calls == [expected_data_tab]


@pytest.mark.parametrize("scenario_tab", ["chat", "shell"])
def test_chat_and_shell_navigate_nowhere_by_default(tmp_path, scenario_tab):
    """chat has no data-tab at all (a persistent panel, not a page); shell
    scenarios are cross-cutting and each has its own real requirement a
    single generic tab click can't express — see the override test below for
    the one that does."""
    fb = _FakeBrowser()
    evidence_mod.collect_browser_evidence(fb, scenario_tab, tmp_path, "some-scenario")
    assert fb.calls == []


def test_shell_portfolio_refilter_is_overridden_to_overview(tmp_path):
    """Its own steps say 'open the overview tab' even though tab: is the
    generic shell category — the one shell scenario with an unambiguous
    real target."""
    fb = _FakeBrowser()
    evidence_mod.collect_browser_evidence(
        fb, "shell", tmp_path, "shell-portfolio-refilter")
    assert fb.calls == ["overview"]


def test_evidence_records_whether_navigation_actually_landed(tmp_path):
    fb_ok = _FakeBrowser(visible=True)
    ev_ok = evidence_mod.collect_browser_evidence(fb_ok, "admin", tmp_path, "s")
    assert ev_ok["navigated_to"] == "admin"

    fb_hidden = _FakeBrowser(visible=False)
    ev_hidden = evidence_mod.collect_browser_evidence(fb_hidden, "admin", tmp_path, "s")
    assert ev_hidden["navigated_to"] is None


def test_unmapped_tab_name_is_not_a_crash(tmp_path):
    """A scenario corpus typo or a new tab: value with no mapping entry yet
    must degrade to "don't navigate", not raise."""
    fb = _FakeBrowser()
    ev = evidence_mod.collect_browser_evidence(fb, "not-a-real-tab", tmp_path, "s")
    assert fb.calls == []
    assert ev["navigated_to"] is None


# ── loop.py::exercise — the browser action must precede the log search ──────

class _RecordingBrowser(_FakeBrowser):
    pass


def _ctx() -> SessionContext:
    return SessionContext(session_id="s", stack="acme", phases=[0, 2])


def test_browser_evidence_is_collected_before_telemetry_is_searched(monkeypatch, tmp_path):
    """The bug this whole fix chases: collect_telemetry() used to run BEFORE
    collect_browser_evidence(), searching Cloud Logging for a request that
    the browser had not made yet — structurally guaranteed to find nothing
    for any path not already produced by a prior/background call."""
    order: list[str] = []

    def _fake_browser_evidence(browser, tab, artifacts_dir, scenario_id, actions=None):
        order.append("browser")
        return {"page_errors": [], "console_errors": [], "failed_responses": []}

    def _fake_telemetry(stack, marker, telemetry_paths, project=None):
        order.append("telemetry")
        return []

    monkeypatch.setattr(evidence_mod, "collect_browser_evidence", _fake_browser_evidence)
    monkeypatch.setattr(evidence_mod, "collect_telemetry", _fake_telemetry)
    monkeypatch.setattr(loop_mod.time, "sleep", lambda s: order.append(f"sleep:{s}"))

    comp = Component(scenario_id="admin-runs-table", tab="admin",
                     telemetry_paths=[{"path": "/api/runs"}])
    loop_mod.exercise(comp, 1, _ctx(), browser=_RecordingBrowser())

    assert order[0] == "browser"
    assert f"sleep:{evidence_mod.TELEMETRY_PROPAGATION_WAIT_SECONDS}" in order
    assert order[-1] == "telemetry"
    assert order.index("browser") < order.index("telemetry")


def test_no_propagation_wait_when_there_is_no_browser_action(monkeypatch):
    """Phase-0-only (no browser) runs have nothing to wait for — the wait
    exists to let a just-made request reach Cloud Logging, not as a blanket
    delay."""
    slept = []
    monkeypatch.setattr(evidence_mod, "collect_telemetry", lambda **k: [])
    monkeypatch.setattr(loop_mod.time, "sleep", lambda s: slept.append(s))

    comp = Component(scenario_id="s", tab="admin", telemetry_paths=[])
    ctx = SessionContext(session_id="s", stack="acme", phases=[0])   # no phase 2
    loop_mod.exercise(comp, 1, ctx, browser=None)

    assert slept == []


# ── loop.py::exercise — navigated_to must survive onto the Attempt ──────────

def test_navigated_to_is_stored_on_the_attempt_not_discarded(monkeypatch):
    """collect_browser_evidence() computes navigated_to and exercise() used to
    let it fall out of scope immediately — the only way to check navigation
    happened was to infer it from which scenarios happened to turn green.
    This is what a run needs to be verified directly instead."""
    def _fake_browser_evidence(browser, tab, artifacts_dir, scenario_id, actions=None):
        return {"page_errors": [], "console_errors": [], "failed_responses": [],
                "navigated_to": "ap-tools"}

    monkeypatch.setattr(evidence_mod, "collect_browser_evidence", _fake_browser_evidence)
    monkeypatch.setattr(evidence_mod, "collect_telemetry", lambda **k: [])
    monkeypatch.setattr(loop_mod.time, "sleep", lambda s: None)

    comp = Component(scenario_id="ap-inbox-triage", tab="ap", telemetry_paths=[])
    att = loop_mod.exercise(comp, 1, _ctx(), browser=_RecordingBrowser())

    assert att.evidence == [{"page_errors": [], "console_errors": [],
                             "failed_responses": [], "navigated_to": "ap-tools"}]


def test_navigated_to_is_none_when_navigation_did_not_land(monkeypatch):
    def _fake_browser_evidence(browser, tab, artifacts_dir, scenario_id, actions=None):
        return {"page_errors": [], "console_errors": [], "failed_responses": [],
                "navigated_to": None}

    monkeypatch.setattr(evidence_mod, "collect_browser_evidence", _fake_browser_evidence)
    monkeypatch.setattr(evidence_mod, "collect_telemetry", lambda **k: [])
    monkeypatch.setattr(loop_mod.time, "sleep", lambda s: None)

    comp = Component(scenario_id="shell-rbac-hidden-tabs", tab="shell", telemetry_paths=[])
    att = loop_mod.exercise(comp, 1, _ctx(), browser=_RecordingBrowser())

    assert att.evidence[0]["navigated_to"] is None


def test_no_evidence_recorded_when_there_is_no_browser_action(monkeypatch):
    """Phase-0-only runs have nothing to record — att.evidence must be empty,
    not a stale value from a previous attempt."""
    monkeypatch.setattr(evidence_mod, "collect_telemetry", lambda **k: [])
    comp = Component(scenario_id="s", tab="admin", telemetry_paths=[])
    ctx = SessionContext(session_id="s", stack="acme", phases=[0])
    att = loop_mod.exercise(comp, 1, ctx, browser=None)
    assert att.evidence == []


def test_attempt_complete_log_line_reports_navigated_to(monkeypatch):
    """The structured log — not just the CLI summary — must carry this, since
    that is what a background/CI run leaves behind to check afterward.

    Monkeypatches the module logger's own .info() directly rather than
    capturing rendered stdout: structlog's global config (renderer, whether
    it's routed through stdlib logging) depends on whichever OTHER test in
    the suite last called configure_logging(), so asserting on the rendered
    text passed standalone and failed inside the full suite — this is
    immune to that ambient state entirely.
    """
    from tests.autonomous.orchestrator.decision import DecisionEngine
    from tests.autonomous.orchestrator.model import Attempt, Verdict

    def _fake_exercise(comp, i, ctx, browser=None):
        att = Attempt(number=i, verdict=Verdict(color="green"))
        att.evidence = [{"navigated_to": "finance"}]
        return att

    monkeypatch.setattr(loop_mod, "exercise", _fake_exercise)

    calls = []
    monkeypatch.setattr(loop_mod.logger, "info",
                        lambda event, **kw: calls.append((event, kw)))

    comp = Component(scenario_id="finance-dscr", tab="finance")
    loop_mod.run_component(comp, _ctx(), engine=DecisionEngine(enabled=False))

    nav_calls = [kw for event, kw in calls if event == "Attempt complete"]
    assert nav_calls, "no 'Attempt complete' log call captured"
    assert nav_calls[0]["navigated_to"] == "finance"
