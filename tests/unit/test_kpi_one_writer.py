"""performance_kpi_daily has ONE writer — pinned structurally.

The rule (CLAUDE.md, Performance KPIs): a second implementation writing this
table is how six tests once passed against an empty list served by dead code.
oem_adapter_ingest.py grew a second actual_kwh upsert anyway; it was removed
2026-08-12 when populate_performance_kpi gained the provider-layer actuals
leg. This guard sweeps the repo so a third writer cannot creep in — the
CRITICAL_CHECKS lesson: one definition, enforced, not remembered.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# The one writer, plus the schema/migration definitions of the table itself.
_ALLOWED_WRITERS = {
    REPO_ROOT / "scripts" / "populate_performance_kpi.py",
}
_ALLOWED_DDL = {"db", "migrations"}   # top-level dirs holding DDL, not writes

_WRITE_RE = re.compile(
    r"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+performance_kpi_daily",
    re.IGNORECASE)


def test_performance_kpi_daily_has_one_writer():
    offenders = []
    for py in REPO_ROOT.rglob("*.py"):
        if "__pycache__" in py.parts or ".git" in py.parts:
            continue
        rel = py.relative_to(REPO_ROOT)
        if py in _ALLOWED_WRITERS or rel.parts[0] in _ALLOWED_DDL:
            continue
        if rel.parts[0] == "tests":
            continue    # tests may seed; production writers are the concern
        try:
            text = py.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        if _WRITE_RE.search(text):
            offenders.append(str(rel))
    assert not offenders, (
        f"performance_kpi_daily written outside populate_performance_kpi.py: "
        f"{offenders} — the KPI table has ONE writer; route new actuals "
        "through _provider_actuals or the AE leg there")


def test_oem_adapter_no_longer_writes_kpi():
    """The specific regression: oem_adapter_ingest's direct upsert."""
    src = (REPO_ROOT / "modules" / "om-manager" / "scripts"
           / "oem_adapter_ingest.py").read_text()
    assert "_upsert_production" not in src.replace(
        "# _resolve_local_site and _upsert_production were removed", "")
    assert not _WRITE_RE.search(src)


def test_provider_actuals_leg_exists():
    """The replacement must exist in the same tree that removed the old
    write — removing R1001's only actuals source without the successor is a
    data gap, not a cleanup."""
    src = (REPO_ROOT / "scripts" / "populate_performance_kpi.py").read_text()
    assert "_provider_actuals" in src
    assert "all_bindings" in src
