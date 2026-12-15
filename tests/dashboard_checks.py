"""tests/dashboard_checks.py — one definition of the dashboard endpoint checks.

Both ``tests/test_cloud_deploy.py::TestAPIEndpoints`` (requests, IAP auth) and
``tests/test_api_endpoints.py`` (urllib, X-API-Key) used to hand-roll the same
~12 endpoint assertions — two implementations of the same contract is exactly
the duplication this repo bans for production code (``core/inverter_names.py``,
``CRITICAL_CHECKS``) and should not keep in test code either: two copies drift.

Every function here takes a *client* (a ``tests.target.DashboardClient`` or
anything with ``.get(path)`` / ``.post(path, json=)`` returning a response
exposing ``.status_code`` / ``.json()`` / ``.text``) and raises ``AssertionError``
on failure — the same shape ``assert`` produces, so it plugs unchanged into a
pytest test body or the standalone runner in ``test_api_endpoints.py``.
"""
from __future__ import annotations

import json
import re

API_CHECKS = ("health", "stats", "agents", "runs", "llm_config", "inverters",
              "om_incidents", "ap_invoices", "inbox_triage", "ar_aging",
              "cash_report", "chat")


def check_health(client):
    r = client.get("/health")
    assert r.status_code == 200, f"/health returned {r.status_code}: {r.text[:200]}"


def check_stats(client):
    r = client.get("/api/stats")
    assert r.status_code == 200, f"/api/stats returned {r.status_code}"
    data = r.json()
    for key in ("total_runs", "successes", "failures", "success_rate"):
        assert key in data, f"Missing key '{key}' in /api/stats response"


def check_agents(client):
    """/api/agents is a dict keyed by agent key (contract verified against the
    live dashboard 2026-08-14 after the office-config refactor)."""
    r = client.get("/api/agents")
    assert r.status_code == 200, f"/api/agents returned {r.status_code}"
    data = r.json()
    assert isinstance(data, dict), f"/api/agents returned {type(data)}"
    expected = {"om_manager", "ar_checker", "ap_checker",
                "cash_management", "ppa_invoicing"}
    missing = expected - set(data.keys())
    assert not missing, f"Missing agents: {missing}. Got keys: {set(data.keys())}"


def check_runs(client):
    r = client.get("/api/runs?limit=5")
    assert r.status_code == 200, f"/api/runs returned {r.status_code}"
    data = r.json()
    assert isinstance(data, list), f"/api/runs returned {type(data)}"


def check_llm_config(client):
    r = client.get("/api/llm")
    assert r.status_code == 200, f"/api/llm returned {r.status_code}"
    text = json.dumps(r.json()).lower()
    assert "gemini" in text or "model" in text, f"Unexpected /api/llm response: {text[:300]}"


def check_inverters(client):
    r = client.get("/api/inverters")
    assert r.status_code == 200, f"/api/inverters returned {r.status_code}"
    data = r.json()
    assert isinstance(data, (list, dict)), f"/api/inverters returned {type(data)}"


def check_om_incidents(client):
    r = client.get("/api/om/incidents")
    assert r.status_code == 200, f"/api/om/incidents returned {r.status_code}"
    data = r.json()
    assert isinstance(data, list), f"/api/om/incidents returned {type(data)}"


def check_ap_invoices(client):
    r = client.get("/api/ap/invoices")
    assert r.status_code == 200, f"/api/ap/invoices returned {r.status_code}"
    data = r.json()
def check_inbox_triage(client):
    r = client.get("/api/ap/inbox-triage")
    assert r.status_code == 200, f"/api/ap/inbox-triage returned {r.status_code}"


def check_ar_aging(client):
    r = client.get("/api/ar/aging")
    assert r.status_code == 200, f"/api/ar/aging returned {r.status_code}"


def check_cash_report(client):
    r = client.get("/api/cash/report")
    assert r.status_code == 200, f"/api/cash/report returned {r.status_code}"


def check_chat(client):
    """POST /api/chat must answer a simple question.

    Behind IAP every request carries X-Goog-IAP-JWT-Assertion, so the
    dashboard's CSRF layer (SOC2 CC6.6 — deliberately) demands a token on
    state-changing calls. The check earns one the way the dashboard's own JS
    does: GET / on the SAME session (the Flask session cookie that
    generate_csrf() pairs the token with rides in the cookie jar) and read the
    <meta name="csrf-token"> tag, then POST with X-CSRFToken. The login-form
    field is the fallback for a deployment where / bounces an unauthenticated
    session to /login. Do NOT switch this to an exemption or drop the header —
    a 400 here without a token is the control working, not a defect.
    """
    page = client.get("/")
    m = (re.search(r'name="csrf-token" content="([^"]+)"', page.text)
         or re.search(r'name="csrf_token" value="([^"]+)"', page.text))
    assert m, (f"neither a csrf-token meta tag nor a csrf_token form field "
               f"rendered (status {page.status_code}) — cannot exercise /api/chat")
    r = client.post("/api/chat",
                    json={"message": "What agents are available?"},
                    headers={"X-CSRFToken": m.group(1)})
    assert r.status_code == 200, f"/api/chat returned {r.status_code}"
    data = r.json()
    assert "response" in data or "answer" in data or "error" not in data, \
        f"Unexpected chat response: {json.dumps(data)[:300]}"


_CHECKERS = {
    "health": check_health, "stats": check_stats, "agents": check_agents,
    "runs": check_runs, "llm_config": check_llm_config,
    "inverters": check_inverters, "om_incidents": check_om_incidents,
    "ap_invoices": check_ap_invoices, "inbox_triage": check_inbox_triage,
    "ar_aging": check_ar_aging, "cash_report": check_cash_report,
    "chat": check_chat,
}


def run_all_api_checks(client) -> list[str]:
    """Run every endpoint check on ``client``; return names of failed checks
    (empty list = all passed). Convenience for the standalone runner."""
    failed = []
    for name in API_CHECKS:
        try:
            _CHECKERS[name](client)
        except Exception as exc:
            failed.append(f"{name}: {type(exc).__name__}: {exc}")
    return failed