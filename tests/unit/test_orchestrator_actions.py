"""Scenario actions: declared interactions actually execute, and failures are
findings, not crashes.

The corpus declared its interactions from day one (steps naming #chat-send,
[data-fin-sub], ...) and `Component.actions` existed in the model — but
nothing ever executed them, so every scenario whose telemetry path fires on a
sub-tab fetch or a calculator POST was structurally yellow: the harness never
looked. Same family as `IAP_REFRESH_THRESHOLD_SECONDS`: scaffolding that
parses is not a feature.

Pinned here:
- perform_actions executes verbs in order and STOPS at the first failure,
  recording it instead of raising
- collect_browser_evidence reloads first, navigates, runs actions, and carries
  the results as evidence
- a failed action makes the browser verdict yellow with an action_failed
  finding; all-ok actions leave it green
- every actioned scenario in the corpus uses only selectors that exist in the
  dashboard DOM (the yaml is checked against dashboard.html, so a renamed
  data-attribute breaks the build, not a 3am production run)

Pure unit tests: fakes only — no Playwright, no network.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.autonomous.orchestrator.browser import OrchestratorBrowser  # noqa: E402
from tests.autonomous.orchestrator.evidence import collect_browser_evidence  # noqa: E402
from tests.autonomous.orchestrator.scenarios import load_all_scenarios  # noqa: E402
from tests.autonomous.orchestrator.verdict import review_browser_evidence  # noqa: E402


class FakeLocator:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def _record(self, verb):
        if self._selector in self._page.failing:
            raise RuntimeError(f"{verb} timeout on {self._selector}")
        self._page.calls.append((verb, self._selector))

    def click(self, timeout=None):
        self._record("click")

    def fill(self, value, timeout=None):
        self._record(f"fill:{value}")

    def wait_for(self, state=None, timeout=None):
        self._record("wait")

    def select_option(self, value):
        self._page.calls.append((f"select:{value}", self._selector))

    def evaluate(self, script):
        return self._page.options.get(self._selector, [])


class FakePage:
    def __init__(self, failing=(), options=None):
        self.calls: list = []
        self.failing = set(failing)
        self.options = options or {}

    def locator(self, selector):
        return FakeLocator(self, selector)

    def wait_for_timeout(self, ms):
        self.calls.append(("pause", ms))


def _browser(page) -> OrchestratorBrowser:
    b = OrchestratorBrowser()
    b._page = page
    return b


# ── perform_actions ──────────────────────────────────────────────────────────

def test_actions_execute_in_order():
    page = FakePage(options={"#bess-site": ["site-1", "site-2"]})
    results = _browser(page).perform_actions([
        {"click": '[data-storage-sub="sizing"]'},
        {"select_first": "#bess-site"},
        {"fill": {"selector": "#bess-power", "value": "100"}},
    ])
    assert [r["ok"] for r in results] == [True, True, True]
    assert ("click", '[data-storage-sub="sizing"]') in page.calls
    assert ("select:site-1", "#bess-site") in page.calls
    assert ("fill:100", "#bess-power") in page.calls


def test_failed_action_is_recorded_and_stops_the_rest():
    page = FakePage(failing={'[data-fin-sub="dscr"]'})
    results = _browser(page).perform_actions([
        {"click": '[data-fin-sub="dscr"]'},
        {"click": '[data-fin-sub="terms"]'},   # must NOT run
    ])
    assert len(results) == 1
    assert results[0]["ok"] is False and "timeout" in results[0]["error"]
    assert ("click", '[data-fin-sub="terms"]') not in page.calls


def test_empty_select_is_a_recorded_failure_not_a_crash():
    page = FakePage(options={"#bess-site": []})
    results = _browser(page).perform_actions([{"select_first": "#bess-site"}])
    assert results[0]["ok"] is False
    assert "no options" in results[0]["error"]


def test_unknown_verb_is_a_recorded_failure():
    results = _browser(FakePage()).perform_actions([{"teleport": "#x"}])
    assert results[0]["ok"] is False


# ── evidence wiring ──────────────────────────────────────────────────────────

class FakeEvidenceBrowser:
    page_errors: list = []
    console_errors: list = []
    failed_responses: list = []
    api_responses: list = []

    def __init__(self):
        self.sequence: list[str] = []

    def reload_dashboard(self):
        self.sequence.append("reload")

    def navigate_to_tab(self, data_tab):
        self.sequence.append(f"nav:{data_tab}")
        return True

    def perform_actions(self, actions):
        self.sequence.append(f"actions:{len(actions)}")
        return [{"action": a, "ok": True} for a in actions]

    def screenshot(self, path):
        return None

    def is_login_page(self):
        return False

    def clear_errors(self):
        pass


def test_evidence_reloads_navigates_then_acts(tmp_path):
    browser = FakeEvidenceBrowser()
    ev = collect_browser_evidence(browser, tab="finance", artifacts_dir=tmp_path,
                                  scenario_id="finance-dscr",
                                  actions=[{"click": "[data-fin-sub=dscr]"}])
    assert browser.sequence == ["reload", "nav:finance", "actions:1"]
    assert ev["actions"] == [{"action": {"click": "[data-fin-sub=dscr]"}, "ok": True}]


# ── verdict: failed actions are findings ─────────────────────────────────────

def test_failed_action_yellows_the_browser_verdict():
    v = review_browser_evidence({
        "actions": [{"action": {"click": "#x"}, "ok": False, "error": "timeout"}],
    })
    assert v.color == "yellow"
    assert v.findings[0]["type"] == "action_failed"
    assert "click" in v.findings[0]["detail"]


def test_all_ok_actions_stay_green():
    v = review_browser_evidence({
        "actions": [{"action": {"click": "#x"}, "ok": True}],
    })
    assert v.color == "green"


# ── the corpus's selectors exist in the dashboard DOM ───────────────────────

def test_every_scenario_action_selector_exists_in_the_dashboard():
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text(
        encoding="utf-8")
    comps = load_all_scenarios(ROOT / "tests" / "autonomous" / "scenarios")
    assert any(c.actions for c in comps), "no scenario declares actions"
    missing = []
    for comp in comps:
        for action in comp.actions:
            for verb in ("click", "select_first", "wait"):
                sel = action.get(verb)
                if not sel:
                    continue
                needle = None
                m = re.fullmatch(r'\[([\w-]+)="([\w-]+)"\]', sel)
                if m:
                    needle = f'{m.group(1)}="{m.group(2)}"'
                elif sel.startswith("#"):
                    needle = f'id="{sel[1:]}"'
                if needle and needle not in html:
                    missing.append(f"{comp.scenario_id}: {sel}")
            spec = action.get("fill")
            if isinstance(spec, dict):
                sel = spec.get("selector", "")
                if sel.startswith("#") and f'id="{sel[1:]}"' not in html:
                    missing.append(f"{comp.scenario_id}: {sel}")
    assert not missing, f"selectors not in dashboard.html: {missing}"


# ── page_unreachable: a failed page load is its own finding ─────────────────

def test_reload_failure_is_a_page_unreachable_verdict():
    v = review_browser_evidence({
        "reload_error": "net::ERR_NAME_NOT_RESOLVED",
        "console_errors": ["noise from the broken page"] * 9,
    })
    assert v.color == "yellow"
    assert v.findings[0]["type"] == "page_unreachable"
    # The broken page's console noise must NOT surface as app findings.
    assert all(f["type"] == "page_unreachable" for f in v.findings)


def test_select_first_polls_for_async_options():
    page = FakePage(options={"#bess-site": []})
    # Options appear after the first poll — simulate the async fetch landing.
    real_evaluate = FakeLocator.evaluate

    def eventually(self, script):
        if len(self._page.calls) >= 1:      # after the first pause
            return ["site-42"]
        return real_evaluate(self, script)

    FakeLocator.evaluate = eventually
    try:
        results = _browser(page).perform_actions([{"select_first": "#bess-site"}])
    finally:
        FakeLocator.evaluate = real_evaluate
    assert results[0]["ok"] is True
    assert ("select:site-42", "#bess-site") in page.calls
