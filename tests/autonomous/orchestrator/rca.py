"""Root Cause Analysis — LLM-in-the-loop analysis of failed component attempts.

Uses the orchestrator-scoped Gemini LLM to analyze telemetry and browser
evidence, identify the root cause of failures, and suggest suspect files.

The LLM client is built from ``autotest_llm_provider`` / ``autotest_llm_model``
in ``config/llm.json`` via ``orchestrator_llm()``.
"""

from __future__ import annotations

import json
import structlog
from typing import Any, Optional

logger = structlog.get_logger(__name__)


def orchestrator_llm() -> Optional[Any]:
    """Build an LLM client for the orchestrator from autotest-scoped config keys.

    Reads ``config/llm.json`` for ``autotest_llm_provider`` and
    ``autotest_llm_model``. Falls back to a default Gemini client if those keys
    are absent (the ``LLMConfig.from_config()`` filter ignores unknown keys).
    """
    from core.config_loader import config_path
    from core.llm_client import LLMClient, LLMConfig

    llm_config_path = config_path("llm.json")
    with open(llm_config_path, encoding="utf-8") as f:
        raw = json.load(f)

    cfg = LLMConfig.from_config(str(llm_config_path))

    # Check for autotest-scoped keys
    autotest_provider = raw.get("autotest_llm_provider", "")
    autotest_model = raw.get("autotest_llm_model", "")

    if autotest_provider and autotest_model:
        # Production policy: the orchestrator runs on Gemini only. Any other
        # third-party router is refused here so a config edit
        # cannot quietly route cloud-job traffic to a third party. The caller
        # catches this and degrades to the heuristic, visibly.
        if autotest_provider.lower() not in ("gemini", "google") or "/" in autotest_model:
            raise ValueError(
                f"autotest_llm_provider={autotest_provider!r} / "
                f"autotest_llm_model={autotest_model!r} is not allowed: the "
                "orchestrator LLM must be a Gemini model served by GEMINI_API_KEY"
            )
        cfg.llm_provider = autotest_provider
        cfg.llm_model = autotest_model
        cfg.gemini_model = autotest_model
        logger.info("Using autotest-scoped LLM", provider=autotest_provider, model=autotest_model)
    else:
        logger.info("No autotest LLM config found, using default Gemini client")

    return LLMClient(cfg)


def analyze_telemetry_failure(
    telemetry_evidence: list[dict],
    component_id: str,
    llm=None,
) -> dict:
    """Analyze telemetry evidence to identify the root cause of a failure.

    Args:
        telemetry_evidence: Evidence dict from evidence.collect_telemetry()
        component_id: Scenario/component identifier
        llm: Optional LLM client for deep analysis

    Returns:
        RCA dict with ``root_cause``, ``suspect_files``, ``confidence``.
    """
    if not llm:
        return _rca_fallback(telemetry_evidence, component_id)

    paths = [e.get("path", "") for e in telemetry_evidence]
    corr_quality = [e.get("correlation_quality", "none") for e in telemetry_evidence]

    system = (
        "You are an SRE root-cause analyst for a solar asset management dashboard. "
        "Analyze the telemetry evidence for a failing component and identify the "
        "most likely root cause. Return ONLY a JSON object with keys:\n"
        "  root_cause: one-sentence description of the most likely cause\n"
        "  suspect_files: comma-separated list of likely suspect file paths\n"
        "  confidence: high/medium/low\n"
        "  correlation_quality_issue: true if correlation quality is poor\n"
    )
    user = (
        f"Component: {component_id}\n"
        f"Telemetry paths: {paths}\n"
        f"Correlation quality: {corr_quality}\n"
        f"Evidence count: {sum(e.get('total_matches', 0) for e in telemetry_evidence)}\n"
        f"Full evidence (truncated): {json.dumps(telemetry_evidence)[:2000]}"
    )

    try:
        result = llm._call_json(system=system, user=user)
        if isinstance(result, dict):
            return {
                "root_cause": result.get("root_cause", "Unknown"),
                "suspect_files": result.get("suspect_files", ""),
                "confidence": result.get("confidence", "low"),
                "correlation_quality_issue": result.get("correlation_quality_issue", False),
            }
    except Exception as exc:
        logger.warning("LLM RCA analysis failed", error=str(exc))

    return _rca_fallback(telemetry_evidence, component_id)


def _rca_fallback(telemetry_evidence: list[dict], component_id: str) -> dict:
    """Fallback RCA when LLM is unavailable."""
    paths = [e.get("path", "") for e in telemetry_evidence]
    corr_quality = [e.get("correlation_quality", "none") for e in telemetry_evidence]

    if "none" in corr_quality:
        return {
            "root_cause": f"No telemetry correlation for {component_id} — possible logging gap",
            "suspect_files": "tests/autonomous/tools/telemetry.py, core/logging_config.py",
            "confidence": "medium",
            "correlation_quality_issue": True,
        }
    return {
        "root_cause": f"Telemetry check failed for {component_id} on paths: {paths}",
        "suspect_files": ", ".join(paths),
        "confidence": "low",
        "correlation_quality_issue": False,
    }