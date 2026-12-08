"""Scenario discovery — find and load scenario YAML files from the scenarios directory.

Reuses the 22 existing scenario YAML files in tests/autonomous/scenarios/.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCENARIOS_DIR = ROOT / "tests" / "autonomous" / "scenarios"


def discovered_scenarios() -> list[Path]:
    """Return sorted list of all scenario YAML paths."""
    return sorted(SCENARIOS_DIR.glob("*.yaml"))


def scenario_ids() -> list[str]:
    """Return all scenario IDs (file stems)."""
    return [p.stem for p in discovered_scenarios()]