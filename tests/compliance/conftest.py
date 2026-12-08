"""
Compliance test session fixtures.

All compliance tests receive the `C` fixture (a ResultsCollector).
At session teardown, results are written to:
  reports/compliance/results.json
  reports/compliance/soc2_iso27001_report.html
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

from tests.compliance.framework import ResultsCollector, generate_html_report

_REPORT_DIR = ROOT / "reports" / "compliance"


@pytest.fixture(scope="session")
def C() -> ResultsCollector:
    """Session-scoped compliance results collector."""
    return ResultsCollector()


def pytest_sessionfinish(session, exitstatus):
    """Write JSON + HTML report after all compliance tests complete."""
    collector: ResultsCollector | None = None
    try:
        collector = session._compliance_collector
    except AttributeError:
        pass

    if collector is None or not collector.results:
        return

    _REPORT_DIR.mkdir(parents=True, exist_ok=True)

    json_path = _REPORT_DIR / "results.json"
    collector.save_json(json_path)
    print(f"\n[compliance] results.json → {json_path}")

    html_path = _REPORT_DIR / "soc2_iso27001_report.html"
    generate_html_report(collector, html_path)
    print(f"[compliance] HTML report  → {html_path}")

    counts = collector.counts()
    score  = collector.score()
    print(f"\n[compliance] Score: {score:.1f}%  "
          f"PASS={counts['PASS']} FAIL={counts['FAIL']} "
          f"PARTIAL={counts['PARTIAL']} MANUAL={counts['MANUAL']}")


# Hook to attach collector to session so sessionfinish can access it
@pytest.fixture(scope="session", autouse=True)
def _attach_collector(request, C):
    request.session._compliance_collector = C
    yield
