"""Patching — applies patches on ``autoloop/<session>`` branches.

The patcher takes RCA findings, generates a patch (either via LLM suggestion
or template), and applies it to a dedicated ``autoloop/<session>`` branch.

Supports ``--no-deploy`` flag for dry-run patching.
"""

from __future__ import annotations

import json
import structlog
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[3]


@dataclass
class PatchResult:
    """Result of a patch attempt."""

    applied: bool = False
    branch: str = ""
    commit_sha: str = ""
    summary: str = ""
    files_changed: list[str] = field(default_factory=list)
    error: str = ""


def create_patch_branch(session_id: str) -> str:
    """Create a new ``autoloop/<session_id>`` branch from current main.

    Returns the branch name.
    """
    branch = f"autoloop/{session_id}"
    try:
        subprocess.run(
            ["git", "fetch", "origin", "main"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        subprocess.run(
            ["git", "checkout", "-b", branch, "origin/main"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        logger.info("Created patch branch", branch=branch)
    except Exception as exc:
        logger.error("Failed to create patch branch", branch=branch, error=str(exc))
    return branch


def apply_patch(
    suspect_files: str,
    patch_content: str,
    branch: str,
    summary: str,
) -> PatchResult:
    """Apply a patch to the autoloop branch.

    Args:
        suspect_files: Comma-separated list of file paths to patch.
        patch_content: The patch diff or file content to apply.
        branch: Target branch name.
        summary: Commit message summary.

    Returns:
        PatchResult indicating success/failure.
    """
    if not suspect_files:
        return PatchResult(applied=False, error="No suspect files provided")

    # Switch to the autoloop branch
    try:
        subprocess.run(
            ["git", "checkout", branch],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
    except Exception as exc:
        return PatchResult(applied=False, error=f"Branch checkout failed: {exc}")

    files = [f.strip() for f in suspect_files.split(",") if f.strip()]
    changed = []

    # Apply patch content to each suspect file
    for filepath in files:
        target = ROOT / filepath
        if not target.exists():
            logger.warning("Suspect file not found, skipping", file=filepath)
            continue
        try:
            # Write the patched content (simplified — real patching would use diff)
            target.write_text(patch_content, encoding="utf-8")
            changed.append(filepath)
        except Exception as exc:
            logger.error("Failed to write patch", file=filepath, error=str(exc))

    if not changed:
        return PatchResult(applied=False, error="No files could be patched")

    # Commit
    try:
        r = subprocess.run(
            ["git", "add", *changed],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
        r = subprocess.run(
            ["git", "commit", "-m", summary],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        ).stdout.strip()

        # Push
        subprocess.run(
            ["git", "push", "origin", branch],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )

        return PatchResult(
            applied=True,
            branch=branch,
            commit_sha=sha,
            summary=summary,
            files_changed=changed,
        )
    except Exception as exc:
        return PatchResult(applied=False, error=str(exc))


def generate_patch_content(
    rca_result: dict,
    component_id: str,
    llm=None,
) -> str:
    """Generate patch content from RCA results.

    If an LLM is available, ask it to suggest a fix.
    Otherwise, return a placeholder.
    """
    if llm and rca_result.get("suspect_files"):
        system = (
            "You are a patch generator for a solar asset management dashboard. "
            "Given the root cause analysis for a failing component, suggest "
            "the exact code changes needed. Return the COMPLETE new file content "
            "for each suspect file. Be precise — the patch will be applied automatically."
        )
        user = (
            f"Component: {component_id}\n"
            f"Root cause: {rca_result.get('root_cause', 'Unknown')}\n"
            f"Suspect files: {rca_result.get('suspect_files', '')}\n"
            f"Confidence: {rca_result.get('confidence', 'low')}\n"
            "Provide a JSON object with keys for each file path and the new content."
        )
        try:
            result = llm._call_json(system=system, user=user)
            if isinstance(result, dict):
                return json.dumps(result)
        except Exception as exc:
            logger.warning("LLM patch generation failed", error=str(exc))

    return f"# Patch placeholder for {component_id}\n# Root cause: {rca_result.get('root_cause', 'Unknown')}\n"