"""The page renews an expired CSRF token and retries ONCE — in a real browser.

Loads the real dashboard.html (Jinja-rendered, every request intercepted) into
headless Chromium. The server is simulated at the HTTP boundary: the first
POST answers the hook's exact CSRF rejection, /api/auth/csrf-token hands out a
new token, and the test asserts the retry carried it — plus the negative cases
(other 400s are not retried; a second rejection is not retried again).

Run where Chromium can launch, e.g. the official image (see
tests/e2e/test_ap_refresh_active_view_browser.py for the docker command).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from jinja2 import Environment  # noqa: E402
from tests.support.browser import chromium  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://dash.test"
REJECT = {"error": "CSRF validation failed — reload the page and retry."}
_USER = {"id": 1, "email": "t@example.com", "display_name": "T", "roles": ["admin"],
         "portfolio_roles": {}, "is_platform_admin": True, "is_api_key": False}


def _html():
    tpl = Environment(autoescape=False).from_string(
        (ROOT / "dashboard" / "templates" / "dashboard.html").read_text())
    return tpl.render(csrf_token=lambda: "OLD", current_user_json=json.dumps(_USER), splash_ms=0)


@pytest.fixture(scope="module")
def browser(request):
    with chromium(request) as b:
        yield b


def _page(browser, approve_answers):
    """approve_answers: list of (status, body) served in order to POST /api/ap/approve."""
    ctx = browser.new_context()
    page = ctx.new_page()
    seen = {"approve_tokens": [], "refreshes": 0}
    html = _html()
    answers = list(approve_answers)

    def handler(route):
        req = route.request
        url = req.url
        if url.rstrip("/") == BASE:
            return route.fulfill(status=200, content_type="text/html", body=html)
        if url.startswith(BASE + "/api/auth/csrf-token"):
            seen["refreshes"] += 1
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({"csrf_token": f"NEW{seen['refreshes']}"}))
        if url.startswith(BASE + "/api/ap/approve") and req.method == "POST":
            seen["approve_tokens"].append(req.headers.get("x-csrftoken"))
            status, body = answers.pop(0)
            return route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
        if url.startswith(BASE):
            return route.fulfill(status=200, content_type="application/json", body="{}")
        return route.fulfill(status=200, content_type="application/javascript", body="")

    page.route("**/*", handler)
    page.goto(BASE + "/")
    page.wait_for_function("typeof refreshFromButton === 'function'")
    return ctx, page, seen


def _approve(page):
    return page.evaluate("""async () => {
      const r = await fetch('/api/ap/approve', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({invoice_id: 7})});
      return {status: r.status, body: await r.json()};
    }""")


def test_an_expired_token_is_renewed_and_the_click_succeeds(browser):
    ctx, page, seen = _page(browser, [(400, REJECT), (200, {"ok": True})])
    out = _approve(page)
    assert out == {"status": 200, "body": {"ok": True}}
    assert seen["approve_tokens"] == ["OLD", "NEW1"], seen
    assert seen["refreshes"] == 1
    # the renewed token is kept for later requests — no refresh per click
    seen["approve_tokens"].clear()
    page.route("**/api/ap/approve", lambda r: (seen["approve_tokens"].append(r.request.headers.get("x-csrftoken")),
                                                r.fulfill(status=200, content_type="application/json", body='{"ok":true}')))
    _approve(page)
    assert seen["approve_tokens"] == ["NEW1"] and seen["refreshes"] == 1
    ctx.close()


def test_a_second_rejection_is_returned_not_retried_again(browser):
    ctx, page, seen = _page(browser, [(400, REJECT), (400, REJECT)])
    out = _approve(page)
    assert out["status"] == 400 and out["body"] == REJECT
    assert len(seen["approve_tokens"]) == 2 and seen["refreshes"] == 1
    ctx.close()


def test_an_ordinary_400_is_not_retried(browser):
    ctx, page, seen = _page(browser, [(400, {"error": "invoice_id required"})])
    out = _approve(page)
    assert out["status"] == 400
    assert seen["approve_tokens"] == ["OLD"] and seen["refreshes"] == 0
    ctx.close()
