"""
E2E test fixtures using pytest-playwright.

Prerequisites:
  pip install pytest-playwright
  playwright install chromium

DUAL-TARGET behaviour:
  - local (default): dashboard at DASHBOARD_URL or http://127.0.0.1:5050; auth is
    the local API-key login flow (DASHBOARD_REQUIRE_AUTH=0 on the server).
  - cloud (SIPP_TEST_TARGET=cloud): requires --allow-cloud-browser too (a
    real browser hitting production through IAP is opt-in, same "default to
    not" posture as --allow-cloud-writes) — base_url then resolves to the
    cloud dashboard and every browser request carries the IAP identity token
    as an extra HTTP header (same pattern TestDashboardGUI / the autonomous
    regressions use), so the IAP-protected page loads for real. Without the
    flag, every test in this directory skips cleanly.

Run only e2e:
  pytest tests/e2e/ -v -m e2e --base-url http://localhost:5050
  SIPP_TEST_TARGET=cloud pytest tests/e2e/ -v -m e2e --allow-cloud-browser
"""
from __future__ import annotations

import os
import pytest
from tests import target
from tests.target import current_target


def _cloud() -> bool:
    return current_target() == "cloud"


@pytest.fixture(scope="session", autouse=True)
def _cloud_browser_gate():
    """DUAL-TARGET safety valve: a bare `SIPP_TEST_TARGET=cloud pytest tests/ -q`
    must not silently drive a real browser against the production dashboard —
    or even resolve its URL. Opt in explicitly with --allow-cloud-browser
    (mirrors the bucket-C writes gate for a different axis — browser
    automation, not DB writes).

    This must run before anything below tries to resolve a cloud URL or IAP
    token: `base_url`/`auth_headers` request this fixture by name so pytest
    sets it up first, rather than a plain module-level `BASE_URL = ...`
    constant computed at import time — that used to call
    `tests.cloud_auth.dashboard_url()` (a live `gcloud` shell-out) on every
    collection under `SIPP_TEST_TARGET=cloud`, regardless of whether
    --allow-cloud-browser was passed. Found in the PR #143 review: the gate
    blocked test *execution* but not that collection-time side effect.
    """
    target.assert_cloud_browser_allowed(
        "tests/e2e drives Playwright against the live dashboard through IAP"
    )


@pytest.fixture(scope="session")
def base_url(_cloud_browser_gate):
    if _cloud():
        return target.dashboard_base_url()
    return os.environ.get("DASHBOARD_URL", "http://localhost:5050")


@pytest.fixture(scope="session")
def auth_headers(_cloud_browser_gate) -> dict:
    """IAP identity-token Bearer header for the cloud target (used to pre-auth
    every browser request so the IAP-protected dashboard renders). Local: none."""
    if not _cloud():
        return {}
    from tests.cloud_auth import identity_token
    return {"Authorization": f"Bearer {identity_token()}"}


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, auth_headers):
    """Under cloud, inject the IAP Bearer header into every request the browser
    context makes (exactly how TestDashboardGUI pre-auths Playwright)."""
    if not auth_headers:
        return browser_context_args
    return {**browser_context_args, "extra_http_headers": auth_headers}


@pytest.fixture()
def page_with_auth(page, base_url):
    """
    Playwright page pre-navigated to the dashboard.
    If auth is required, uses local-login (API key flow).
    """
    page.goto(f"{base_url}/")
    # If redirected to login, fill in the bypass credentials
    if "/login" in page.url:
        api_key = os.environ.get("DASHBOARD_API_KEY", "")
        if api_key:
            page.fill("#api-key-input, input[name='api_key']", api_key)
            page.click("button[type=submit]")
            page.wait_for_url(f"{base_url}/", timeout=5000)
    return page
