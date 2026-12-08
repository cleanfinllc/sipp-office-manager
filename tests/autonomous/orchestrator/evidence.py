"""Evidence collection — telemetry correlation and browser evidence gathering.

Combines data from Cloud Logging (telemetry) and the Playwright browser session
to produce evidence for each component attempt.
"""

from __future__ import annotations

import structlog
from datetime import datetime, timezone
from pathlib import Path

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[3]

# Scenario `tab:` -> the real dashboard `data-tab` attribute
# (dashboard/templates/dashboard.html). Not a 1:1 rename everywhere — "ap" is
# the scenario corpus's short name for the "AP Tools" nav item, whose actual
# attribute is "ap-tools".
#
# "chat" and "shell" map to None DELIBERATELY, not by omission:
#   - chat has no data-tab at all — #chat-input/#chat-send/#qp-bar are a
#     persistent panel, not a page you switch to (confirmed: no
#     data-tab="chat" exists in the template).
#   - shell scenarios are cross-cutting shell/nav behaviour, each with its
#     own real requirement that a single generic tab click can't express:
#     shell-splash-dismiss needs the landing page before any click,
#     shell-rbac-hidden-tabs inspects the visible nav SET itself,
#     shell-portfolio-refilter needs "overview" specifically (handled below),
#     and shell-nav-all-tabs needs ALL 15 tabs in sequence — genuine
#     multi-tab step execution this mechanical sweep does not attempt (see
#     scenarios.py: "NEVER pretends to execute" scenario steps). Landing on
#     the default page for these is the correct behaviour, not a shortfall.
_SCENARIO_TAB_TO_DATA_TAB: dict[str, str] = {
    "admin": "admin",
    "ap": "ap-tools",
    "finance": "finance",
    "om-console": "om-console",
    "om-field": "om-field",
    "overview": "overview",
    "storage": "storage",
}

# shell-portfolio-refilter's own steps say "open the overview tab" even
# though its `tab:` is the generic "shell" category — this is the one shell
# scenario with an unambiguous real target.
_SCENARIO_ID_OVERRIDE: dict[str, str] = {
    "shell-portfolio-refilter": "overview",
}

# Cloud Run request logs take a few seconds to reach Cloud Logging after the
# request completes (measured live 2026-08-18: correlate() succeeded reliably
# with a 5-8s wait, consistently failed with none). Querying immediately
# after the browser action races the log pipeline, not just Cloud Logging's
# read-quota — same "no" either way if you don't wait for it.
TELEMETRY_PROPAGATION_WAIT_SECONDS = 6


def collect_telemetry(
    stack: str,
    marker: str,
    telemetry_paths: list[dict],
    project: str | None = None,
) -> list[dict]:
    """Correlate telemetry for the given paths since the marker.

    Uses ``tests/autonomous/tools/telemetry.py`` under the hood.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    from tests.autonomous.tools.telemetry import correlate

    all_evidence = []
    for t_path in telemetry_paths:
        path = t_path.get("path", "")
        expect_status = t_path.get("expect_status")
        result = correlate(
            path=path,
            status=expect_status,
            marker=marker,
            stack=stack,
            project=project,
        )
        all_evidence.append({
            "path": path,
            "expect_status": expect_status,
            "correlation_quality": result.get("correlation_quality", "none"),
            "total_matches": result.get("total_matches", 0),
            "results": result.get("results", []),
        })
    return all_evidence


def collect_browser_evidence(
    browser,
    tab: str,
    artifacts_dir: Path | str,
    scenario_id: str,
    actions: list[dict] | None = None,
) -> dict:
    """Navigate to the scenario's tab, THEN capture browser evidence.

    Navigation used to be a no-op in two independent ways: this function
    received `tab` and never used it, and browser.navigate_to_tab()'s own
    selector couldn't have matched the real DOM even if called. The browser
    sat on the landing page for all 21 scenarios in every pass, so a
    telemetry check for anything other than the landing page's own /api/stats
    call was structurally guaranteed to find nothing — not a defect in the
    dashboard, a defect in never having looked. Fixed together because
    neither half is useful without the other.

    Screenshot/error capture is what actually needs `evidence`; navigation is
    what makes it evidence OF something.
    """
    artifacts = Path(artifacts_dir)
    artifacts.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%H%M%S")
    screenshot_path = str(artifacts / f"{scenario_id}_{ts}.png")

    # Fresh load per attempt: load-time telemetry paths fire after this
    # attempt's marker (they can never correlate otherwise), and the previous
    # scenario's sub-tab clicks can't leak state into this one.
    reload_error = ""
    if hasattr(browser, "reload_dashboard"):
        try:
            browser.reload_dashboard()
        except Exception as exc:
            # Recorded, not just logged: an attempt against an unloadable page
            # (run 4 hit a transient DNS blip here) measures nothing, and its
            # verdict must say "page unreachable", not "no telemetry
            # correlation" plus the broken page's console noise.
            reload_error = str(exc)[:200]
            logger.warning("Dashboard reload failed", scenario=scenario_id,
                           error=reload_error)

    data_tab = _SCENARIO_ID_OVERRIDE.get(scenario_id) or _SCENARIO_TAB_TO_DATA_TAB.get(tab)
    navigated = False
    if data_tab:
        navigated = browser.navigate_to_tab(data_tab)

    # The scenario's declared interactions — the part of a journey a tab
    # switch alone can't reach (a sub-tab's fetch, a calculator's POST).
    action_results: list[dict] = []
    if actions and hasattr(browser, "perform_actions"):
        action_results = browser.perform_actions(actions)

    evidence = {
        "screenshot": browser.screenshot(screenshot_path),
        "page_errors": list(browser.page_errors),
        "console_errors": list(browser.console_errors),
        "failed_responses": list(browser.failed_responses),
        # Every /api/ response the page made this attempt — ground truth that
        # splits a no_correlation finding into "request never fired" (scenario
        # defect) vs "fired but unfound in Cloud Logging" (correlator defect).
        "api_responses": list(getattr(browser, "api_responses", [])),
        "actions": action_results,
        "reload_error": reload_error,
        "navigated_to": data_tab if navigated else None,
        # The 2026-08-19 session spent 2.6h photographing the login card while
        # reporting telemetry yellows; auth loss must be named as itself.
        "login_page": (bool(getattr(browser, "is_login_page", lambda: False)())
                       if not navigated else False),
    }
    browser.clear_errors()
    return evidence