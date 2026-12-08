"""Which infra health checks are critical — one definition, two readers.

`modules/infra-check/scripts/run-infra-check.py` decides the run's exit code
from this set; `dashboard/blueprints/ops.py` colours the Infra panel from it.
They each carried their own copy and had already drifted: the dashboard's copy
omitted `cloud_sql_finance`, `dashboard_local` and all four `schema_*` checks,
so a run that exited RED because a schema check was down still painted the panel
YELLOW. That is the same defect the schema-routing work (W2) exists to prevent —
two places encoding one rule, disagreeing quietly, with the disagreement showing
up as false comfort rather than as an error.

A check belongs here when something downstream *cannot run* without it. A
non-critical check failing is news for the panel, not a reason to fail the agent
and block every agent behind it via `Supervisor.can_proceed`.
"""
from __future__ import annotations

CRITICAL_CHECKS: frozenset[str] = frozenset({
    # LLM — routing, review and every analyst answer
    "gemini_api",
    # Mail — the four mailboxes agents read and draft from. The keys still say
    # "gmail" because they are the stable identity the dashboard's remediation
    # hints and every historical run record key on; the CHECK behind them is
    # backend-aware and probes whichever backend tenant.json selects. Renaming
    # them would orphan that history to fix a cosmetic mismatch.
    "gmail_om", "gmail_ar", "gmail_ap", "gmail_invoicing",
    # Databases — no agent runs without its own
    "cloud_sql_om", "cloud_sql_ar", "cloud_sql_ap", "cloud_sql_office",
    "cloud_sql_finance",
    # Telemetry — O&M, curtailment, KPI and storage all source from it
    "alsoEnergy_api",
    # Platform
    "dashboard_local",
    # Schema drift — a missing column fails the agent that SELECTs it
    "schema_om", "schema_ar", "schema_ap", "schema_office", "schema_finance",
})


def overall_status(statuses: dict[str, str]) -> str:
    """`{check_name: 'pass'|'warn'|'fail'} → 'green' | 'yellow' | 'red'`."""
    if any(s == "fail" for name, s in statuses.items() if name in CRITICAL_CHECKS):
        return "red"
    if any(s in ("warn", "fail") for s in statuses.values()):
        return "yellow"
    return "green"
