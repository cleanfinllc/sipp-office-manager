"""Run tracking — writes orchestrator session records to the findings ledger.

Reuses ``tests/autonomous/tools/ledger.py`` for append-only findings.
"""

from __future__ import annotations

import structlog
from pathlib import Path

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[3]
FINDINGS_DIR = ROOT / "tests" / "autonomous" / "findings"


def record_finding(
    session: str,
    scenario: str,
    severity: str,
    browser_evidence: str = "",
    log_evidence: str = "",
    revision: str = "",
    suspect_files: str = "",
    patch_status: str = "pending",
    regression_test: str = "",
) -> str:
    """Record one finding to the JSONL ledger. Returns the finding ID."""
    import sys
    sys.path.insert(0, str(ROOT))
    from tests.autonomous.tools.ledger import append_record

    record = {
        "session": session,
        "scenario": scenario,
        "severity": severity,
        "browser_evidence": browser_evidence,
        "log_evidence": log_evidence,
        "revision": revision,
        "suspect_files": suspect_files,
        "patch_status": patch_status,
        "regression_test": regression_test,
    }
    return append_record(record)


def render_session_report(session: str) -> str:
    """Render the markdown report for a session."""
    import sys
    sys.path.insert(0, str(ROOT))
    from tests.autonomous.tools.ledger import render_report

    return render_report(session)