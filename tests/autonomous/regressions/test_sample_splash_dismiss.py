"""Template regression from an autonomous session.

Copy this file, name it for the confirmed defect, and replace the locators with
the ones captured via ``browser_generate_locator`` during the session. Verify
it RED against the unpatched revision BEFORE the patch and green after — a
test that has never been red proves nothing.

Every confirmed defect leaves a file like this. See README.md in this
directory for the rules.
"""
from __future__ import annotations

import pytest

from tests.capabilities import autonomous_regressions_reason

pytestmark = [
    pytest.mark.autonomous,
    pytest.mark.skipif(
        bool(autonomous_regressions_reason()),
        reason=f"autonomous regressions: {autonomous_regressions_reason()}",
    ),
]


@pytest.fixture(scope="session")
def dash_url() -> str:
    from tests.cloud_auth import dashboard_url
    try:
        return dashboard_url()
    except (RuntimeError, FileNotFoundError, OSError) as e:
        pytest.skip(f"live GCP deployment required — {e}")


@pytest.fixture(scope="session")
def auth_headers() -> dict:
    from tests.cloud_auth import identity_token
    try:
        return {"Authorization": f"Bearer {identity_token()}"}
    except (RuntimeError, FileNotFoundError, OSError) as e:
        pytest.skip(f"gcloud identity token required — {e}")


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, auth_headers):
    """Carry the IAP bearer on every browser request.

    WITHOUT THIS THE TEST PASSES BY NEVER REACHING THE APP. An unauthenticated
    page.goto() lands on Google's IAP sign-in page, where #splash does not
    exist, so `count() == 0` is satisfied by the absence of the whole
    dashboard. Same family as the skips that read "environment unavailable"
    while really meaning "looking for the wrong name": copy this fixture into
    every regression you generate from a session.
    """
    return {**browser_context_args, "extra_http_headers": auth_headers}


def test_splash_overlay_does_not_block_first_interaction(page, dash_url):
    """Splash overlay must clear within splash_duration_ms, and the first click
    afterwards must land on the target element rather than the overlay.

    Expectations derive from the config resolver — never a tenant literal.
    """
    from core.config_loader import get_config
    splash_ms = int((get_config("llm") or {}).get("splash_duration_ms", 20000))

    page.goto(dash_url, wait_until="domcontentloaded")

    # Prove we are on the DASHBOARD before asserting anything about it. The
    # nav rail is the cheapest positive signal that IAP let us through; every
    # assertion below is meaningless without it.
    page.wait_for_selector("[data-tab]", timeout=30_000)

    # The overlay sits above the whole page for splash_duration_ms; waiting it
    # out is the only honest path (a click before then hits the overlay).
    page.wait_for_timeout(splash_ms)
    splash = page.locator("#splash")
    assert splash.count() == 0 or not splash.first.is_visible(), \
        "#splash still visible after splash_duration_ms"

    # The click the splash used to eat must now land on the real control.
    first_tab = page.locator("[data-tab]").first
    first_tab.click(timeout=5_000)
