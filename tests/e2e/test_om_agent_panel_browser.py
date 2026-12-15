"""The O&M case-agent panel, driven in a real browser.

Loads the real dashboard.html (Jinja-rendered, every request intercepted) into
headless Chromium, simulating the server at the HTTP boundary. It pins what the
panel promised and no test exercised: Approve / Edit / Reject send the right
request; the shadow log shows what actually happened; evidence references are
clickable; every status has a tab; and vendor-controlled text is rendered as
text, never as markup.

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
_USER = {"id": 1, "email": "t@example.com", "display_name": "T", "roles": ["admin"],
         "portfolio_roles": {}, "is_platform_admin": True, "is_api_key": False}

EVIL = '<img src=x onerror="window.__pwned=1">'
PENDING = {
    "proposal_id": 11, "incident_id": 42, "action": "draft_vendor_followup",
    "args": {"body_paragraph": "Any update on the visit?"},
    "rationale": "no reply for 5 days " + EVIL,
    "evidence_refs": ["message:m1", "message:m2"], "confidence": 0.7,
    "mode": "propose", "status": "pending", "blocked_reason": None,
    "ae_site_name": "Synthetic Solar", "ae_inverter_name": "INV-1",
    "edited_args": None, "actual": None,
}
SHADOW = dict(PENDING, proposal_id=12, mode="shadow", status="shadow",
              action="escalate_to_human", actual="dispatch 11-04")
CASE = {"incident_id": 42, "thread_status": "ok", "facts": [],
        "rendered": "CASE FILE\n" + "filler\n" * 80
                    + "--- message id=m2 from=v@example.com date=d\n" + EVIL + "\n"}


def _html():
    tpl = Environment(autoescape=False).from_string(
        (ROOT / "dashboard" / "templates" / "dashboard.html").read_text())
    return tpl.render(csrf_token=lambda: "TOK", current_user_json=json.dumps(_USER),
                      splash_ms=0)


@pytest.fixture(scope="module")
def browser(request):
    with chromium(request) as b:
        yield b


def _page(browser, decide_status=200, run_states=None):
    ctx = browser.new_context()
    page = ctx.new_page()
    seen = {"decides": [], "lists": [], "runs": [], "polls": 0}
    states = list(run_states or [])
    html = _html()

    def handler(route):
        req = route.request
        url = req.url
        if url.rstrip("/") == BASE:
            return route.fulfill(status=200, content_type="text/html", body=html)
        if "/api/om/agent/proposals/" in url and url.endswith("/decide"):
            seen["decides"].append(json.loads(req.post_data or "{}")
                                   | {"url": url.split("/api")[1]})
            return route.fulfill(status=decide_status, content_type="application/json",
                                 body=json.dumps({"status": "executed"} if decide_status == 200
                                                 else {"error": "proposal is executed, not pending"}))
        if "/api/om/agent/proposals" in url:
            status = url.split("status=")[1].split("&")[0]
            seen["lists"].append(status)
            rows = {"pending": [PENDING], "shadow": [SHADOW]}.get(status, [])
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({"proposals": rows}))
        if url.startswith(BASE + "/api/om/agent/run/status"):
            seen["polls"] += 1
            body = states.pop(0) if states else {"state": "ok", "done": True,
                                                 "proposals": [], "run": {}}
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps(body))
        if url.startswith(BASE + "/api/om/agent/run") and req.method == "POST":
            seen["runs"].append(json.loads(req.post_data or "{}"))
            return route.fulfill(status=202, content_type="application/json",
                                 body=json.dumps({"incident_id": 42, "status": "queued",
                                                  "trigger_key": "manual:t:2026-11-12T09:00:00"}))
        if "/api/om/agent/case/" in url:
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps(CASE))
        if url.startswith(BASE):
            return route.fulfill(status=200, content_type="application/json", body="{}")
        return route.fulfill(status=200, content_type="application/javascript", body="")

    page.route("**/*", handler)
    page.goto(BASE + "/")
    page.wait_for_function("typeof loadOmAgent === 'function'")
    page.evaluate("document.getElementById('tab-om-console').style.display=''")
    page.evaluate("loadOmAgent()")
    page.wait_for_selector("#om-agent-rows [data-decide='approve']")
    return ctx, page, seen


def test_approve_sends_the_decision_and_refreshes(browser):
    ctx, page, seen = _page(browser)
    page.click("[data-decide='approve']")
    page.wait_for_timeout(300)
    assert seen["decides"] == [{"decision": "approve",
                                "url": "/om/agent/proposals/11/decide"}], seen
    assert len(seen["lists"]) >= 2, "the list was not reloaded after deciding"
    ctx.close()


def test_reject_sends_reject(browser):
    ctx, page, seen = _page(browser)
    page.click("[data-decide='reject']")
    page.wait_for_timeout(200)
    assert seen["decides"][0]["decision"] == "reject"
    ctx.close()


def test_edit_sends_the_edited_arguments_with_approve(browser):
    ctx, page, seen = _page(browser)
    page.once("dialog", lambda d: d.accept(json.dumps({"body_paragraph": "edited text"})))
    page.click("[data-decide='edit']")
    page.wait_for_timeout(200)
    assert seen["decides"][0]["decision"] == "approve"
    assert seen["decides"][0]["edited_args"] == {"body_paragraph": "edited text"}
    ctx.close()


def test_edit_refuses_non_object_json_and_sends_nothing(browser):
    ctx, page, seen = _page(browser)
    page.once("dialog", lambda d: d.accept("[1, 2]"))
    page.click("[data-decide='edit']")
    page.wait_for_timeout(200)
    assert seen["decides"] == []
    assert "JSON object" in page.inner_text("#om-agent-error")
    ctx.close()


def test_a_409_is_shown_to_the_operator(browser):
    ctx, page, seen = _page(browser, decide_status=409)
    page.click("[data-decide='approve']")
    page.wait_for_function(
        "document.getElementById('om-agent-error').textContent.includes('not pending')")
    ctx.close()


def test_arguments_and_clickable_evidence_refs_are_shown(browser):
    ctx, page, _ = _page(browser)
    # <details> is collapsed, so read textContent rather than rendered text.
    shown = page.eval_on_selector("#om-agent-rows details pre", "e => e.textContent")
    assert json.loads(shown) == {"body_paragraph": "Any update on the visit?"}
    refs = page.eval_on_selector_all("#om-agent-rows [data-ref]", "els => els.map(e => e.dataset.ref)")
    assert refs == ["message:m1", "message:m2"]
    page.click("[data-ref='message:m2']")
    page.wait_for_selector("#om-agent-case-text:visible")
    assert page.eval_on_selector("#om-agent-case-text", "e => e.scrollTop") > 0, \
        "clicking a reference did not jump to the cited message"
    ctx.close()


def test_every_status_has_a_tab_so_no_row_is_unreachable(browser):
    ctx, page, seen = _page(browser)
    tabs = page.eval_on_selector_all("[data-agent-tab]", "els => els.map(e => e.dataset.agentTab)")
    assert set(tabs) == {"pending", "shadow", "executed", "failed", "blocked",
                         "rejected", "approving"}
    ctx.close()


def test_the_shadow_log_shows_what_actually_happened(browser):
    ctx, page, _ = _page(browser)
    page.click("[data-agent-tab='shadow']")
    page.wait_for_selector("#om-agent-rows >> text=what actually happened")
    assert "dispatch 11-04" in page.inner_text("#om-agent-rows")
    assert page.query_selector("#om-agent-rows [data-decide]") is None, \
        "a shadow row offered Approve/Reject"
    ctx.close()


def test_vendor_controlled_text_is_text_not_markup(browser):
    ctx, page, _ = _page(browser)
    page.click("[data-case='42']")
    page.wait_for_selector("#om-agent-case-text:visible")
    page.wait_for_timeout(200)
    assert page.evaluate("window.__pwned") is None, "vendor text executed as markup"
    assert "<img" in page.inner_text("#om-agent-case-text")
    assert page.query_selector("#om-agent-rows img, #om-agent-case-text img") is None
    ctx.close()


def test_ask_agent_queues_then_polls_until_the_run_finishes(browser):
    """The run outlives the 30 s load-balancer cut, so the page must poll."""
    ctx, page, seen = _page(browser, run_states=[
        {"state": "queued", "done": False},
        {"state": "running", "done": False},
        {"state": "ok", "done": True, "run": {}, "proposals": [{"action": "no_action"}]},
    ])
    page.fill("#om-agent-ticket", "42")
    page.click("#om-agent-ask-btn")
    page.wait_for_function(
        "document.getElementById('om-agent-error').textContent.includes('queued')")
    assert page.is_disabled("#om-agent-ask-btn"), "a second click could start a second run"
    page.wait_for_function(
        "document.getElementById('om-agent-error').textContent.includes('Agent finished #42')",
        timeout=20000)
    assert seen["runs"] == [{"incident_id": 42}]
    assert seen["polls"] == 3
    assert "1 proposal" in page.inner_text("#om-agent-error")
    assert not page.is_disabled("#om-agent-ask-btn")
    ctx.close()


def test_a_run_that_never_started_says_so(browser):
    ctx, page, _ = _page(browser, run_states=[
        {"state": "never_started", "done": True, "run": {}, "proposals": []}])
    page.fill("#om-agent-ticket", "42")
    page.click("#om-agent-ask-btn")
    page.wait_for_function(
        "document.getElementById('om-agent-error').textContent.includes('never started')",
        timeout=15000)
    ctx.close()
