"""Scenario loading and validation.

Consumes the deterministic fields from scenario YAML files:
``id``, ``title``, ``tab``, ``risk``, ``steps``, ``assertions``, ``telemetry``,
``cleanup``, and the optional ``actions`` block.

Passes English prose to the LLM as context — NEVER pretends to execute it.
"""

from __future__ import annotations

import yaml
import structlog
from pathlib import Path
from tests.autonomous.orchestrator.model import Component
from typing import Optional

logger = structlog.get_logger(__name__)


def load_scenario(path: Path) -> Optional[Component]:
    """Load a single scenario YAML file into a Component model.

    Returns None if the file cannot be parsed or lacks an ``id``.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse scenario YAML", path=str(path), error=str(exc))
        return None

    if not raw or not raw.get("id"):
        return None

    telemetry = raw.get("telemetry", []) or []
    if isinstance(telemetry, dict):
        telemetry = [telemetry]

    component = Component(
        scenario_id=str(raw["id"]),
        title=str(raw.get("title", "")),
        risk=str(raw.get("risk", "read_only")),
        tab=str(raw.get("tab", "")),
        telemetry_paths=telemetry,
        actions=raw.get("actions", []) or [],
        cleanup=str(raw.get("cleanup", "none")),
        opt_in=bool(raw.get("opt_in", False)),
    )
    return component


def load_all_scenarios(scenarios_dir: Path) -> list[Component]:
    """Load all scenario YAML files from a directory."""
    components = []
    for yaml_file in sorted(scenarios_dir.glob("*.yaml")):
        comp = load_scenario(yaml_file)
        if comp:
            components.append(comp)
    logger.info("Loaded scenarios", count=len(components), source=str(scenarios_dir))
    return components


def filter_by_risk(components: list[Component], max_risk: str) -> list[Component]:
    """Filter components by risk level (read_only < destructive)."""
    risk_order = {"read_only": 0, "risky": 1, "destructive": 2}
    threshold = risk_order.get(max_risk, 0)
    return [c for c in components if risk_order.get(c.risk, 0) <= threshold]