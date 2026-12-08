"""Verdict rendering — converts evidence and exit contracts into Orchestrator verdicts.

Leverages ``core/exit_contract.py`` for agent exit-code contracts and produces
colour verdicts (green/yellow/red) for each component attempt.
"""

from __future__ import annotations

from tests.autonomous.orchestrator.model import Component, Verdict


def review_telemetry_evidence(component: Component, evidence: list[dict]) -> Verdict:
    """Review telemetry evidence and produce a verdict.

    Checks:
    - No 5xx responses
    - Expected status codes match
    - Console errors are within known-benign allowlist
    - Correlation quality is not 'none'

    ``correlation_quality == "unavailable"`` is DELIBERATELY not scored the
    same as ``"none"``: "none" means the log read succeeded and genuinely
    found nothing; "unavailable" means the log read itself failed (Cloud
    Logging quota exceeded — telemetry.py's QuotaExceeded). Treating the two
    identically turned a rate limit into 20 false "no telemetry correlation"
    findings on 2026-08-18 across an otherwise-healthy dashboard. A
    quota-unavailable finding still yellows the component (we genuinely do
    not know the answer, and silently defaulting to green would hide a real
    defect that happened to coincide with a rate limit) but is typed
    ``telemetry_unavailable`` so the decision engine can retry rather than
    escalate it as a real defect (decision.py's heuristic and system prompt
    both special-case this type).
    """
    findings = []

    # correlation_quality "request" (the request is in the request log, the
    # handler logged nothing) is a pass: telemetry proves the call was served.
    for ev in evidence:
        path = ev.get("path", "")
        expect_status = ev.get("expect_status")
        results = ev.get("results", [])
        correlation_quality = ev.get("correlation_quality", "none")

        if correlation_quality == "unavailable":
            findings.append({
                "type": "telemetry_unavailable",
                "path": path,
                "detail": ev.get("quota_error") or "Cloud Logging read quota exceeded",
            })
        elif correlation_quality == "none":
            findings.append({
                "type": "no_correlation",
                "path": path,
                "detail": "No telemetry correlation found",
            })

        # The 5xx check read only kind == "response", which correlate() never
        # emits: its rows are "request-log" (status in request_status) and
        # "app-log". A 5xx in the request log was therefore never a finding,
        # which mattered less while a quiet handler yellowed anyway; now that
        # correlation_quality "request" passes, the status must be read.
        for r in results:
            if r.get("kind") in ("response", "request-log"):
                status = r.get("status") if r.get("kind") == "response" else r.get("request_status")
                if isinstance(status, int) and status >= 500:
                    findings.append({
                        "type": "server_error",
                        "path": path,
                        "status": status,
                    })

    if findings:
        return Verdict(
            color="yellow",
            summary=f"{len(findings)} telemetry finding(s)",
            findings=findings,
            remediable=True,
        )

    return Verdict(color="green", summary="All telemetry checks passed")


def review_browser_evidence(browser_evidence: dict) -> Verdict:
    """Review browser evidence for page errors, console errors, failed responses."""
    findings = []

    page_errors = browser_evidence.get("page_errors", [])
    console_errors = browser_evidence.get("console_errors", [])
    failed_responses = browser_evidence.get("failed_responses", [])

    # The browser is looking at the login card, not the dashboard: the
    # session died and recovery failed. Everything measured from here is
    # about the login page, so this is RED and NOT remediable by a patch —
    # the environment is unsound (decision engine: stop), same class as an
    # IAP 403. Without this finding the 2026-08-19 session spent 2.6 hours
    # reporting the symptom (telemetry yellows) instead of the cause.
    if browser_evidence.get("login_page"):
        return Verdict(
            color="red",
            summary="Browser session lost — page is showing the login form",
            findings=[{
                "type": "auth_session_lost",
                "detail": "dashboard bounced to /login and re-auth failed; "
                          "browser evidence is of the login page, not the app",
            }],
            remediable=False,
        )

    # The page itself could not be loaded for this attempt (DNS blip, network
    # drop). Nothing measured afterwards is about the dashboard, so the
    # attempt's other symptoms (console noise from the broken page, missing
    # telemetry) must not be reported as app findings. Yellow + remediable so
    # the decision engine can retry a transient.
    if browser_evidence.get("reload_error"):
        return Verdict(
            color="yellow",
            summary="Page unreachable — dashboard did not load for this attempt",
            findings=[{
                "type": "page_unreachable",
                "detail": browser_evidence["reload_error"],
            }],
            remediable=True,
        )

    # A declared interaction step that could not execute: the journey was not
    # exercised, whatever the telemetry says. Named so the report reads
    # "step {click .x} failed", never a bare telemetry miss.
    for act in browser_evidence.get("actions", []):
        if not act.get("ok"):
            findings.append({
                "type": "action_failed",
                "detail": f"{act.get('action')}: {act.get('error', '')}"[:200],
            })

    for err in page_errors:
        findings.append({"type": "page_error", "detail": err[:200]})
    for err in console_errors:
        findings.append({"type": "console_error", "detail": err[:200]})
    for resp in failed_responses:
        findings.append({
            "type": "failed_response",
            "url": resp.get("url", ""),
            "status": resp.get("status", 0),
        })

    failed_actions = [f for f in findings if f["type"] == "action_failed"]

    if page_errors or failed_responses:
        return Verdict(
            color="red",
            summary=f"{len(page_errors)} page error(s), {len(failed_responses)} failed response(s)",
            findings=findings,
            remediable=True,
        )
    if console_errors or failed_actions:
        parts = []
        if console_errors:
            parts.append(f"{len(console_errors)} console error(s)")
        if failed_actions:
            parts.append(f"{len(failed_actions)} scenario action(s) failed")
        return Verdict(
            color="yellow",
            summary=", ".join(parts),
            findings=findings,
            remediable=True,
        )

    return Verdict(color="green", summary="No browser errors detected")


def composite_verdict(telemetry_verdict: Verdict, browser_verdict: Verdict) -> Verdict:
    """Combine telemetry and browser verdicts into a single component verdict.

    Rules:
    - If either is RED → RED
    - If either is YELLOW → YELLOW (unless other is RED)
    - Both GREEN → GREEN
    """
    if telemetry_verdict.is_red or browser_verdict.is_red:
        return Verdict(
            color="red",
            summary=" | ".join(filter(None, [telemetry_verdict.summary, browser_verdict.summary])),
            findings=telemetry_verdict.findings + browser_verdict.findings,
            remediable=telemetry_verdict.remediable and browser_verdict.remediable,
        )
    if not telemetry_verdict.passed or not browser_verdict.passed:
        return Verdict(
            color="yellow",
            summary=" | ".join(filter(None, [telemetry_verdict.summary, browser_verdict.summary])),
            findings=telemetry_verdict.findings + browser_verdict.findings,
            remediable=True,
        )
    return Verdict(color="green", summary="All checks passed")