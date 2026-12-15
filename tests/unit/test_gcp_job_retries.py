"""E1 — Cloud Run job retries are per-job, default 0, and justified.

Every job was created with `max_retries=1`. Measured 2026-10-13: when
`sipp-ap-checker` exited 1 on a deterministic FileNotFoundError (a trashed
PDF), Cloud Run re-ran the WHOLE task (#1896). It re-fetched from Gmail, wrote a
second `failure` run and paid for a second supervisor review — and the
fetch-mail status poller, which correlates on the FIRST run id, never showed
the operator the retry.

A retry is only right when a failure is plausibly transient AND the job is
idempotent. Most of these agents write mail drafts, Drive files or DB rows.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "infra" / "gcp" / "__main__.py"
SRC = PROGRAM.read_text()


def _module_assignments() -> dict:
    found = {}
    for node in ast.parse(SRC).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                found[node.target.id] = node.value
    return found


def test_the_retry_default_is_zero():
    assert ast.literal_eval(_module_assignments()["_JOB_RETRIES_DEFAULT"]) == 0


def test_the_retry_table_is_data_not_prose():
    table = ast.literal_eval(_module_assignments()["_JOB_RETRIES"])
    assert isinstance(table, dict), "_JOB_RETRIES must be a name -> retries table"


def test_ap_checker_has_zero_retries():
    """The job whose retry re-ran the whole pipeline for one missing PDF."""
    table = ast.literal_eval(_module_assignments()["_JOB_RETRIES"])
    assert table.get("sipp-ap-checker", 0) == 0


def test_no_job_is_left_at_one_retry():
    """This PR ships 0 for every job. Re-enabling one is a deliberate change
    that must land as a table entry with a reason (test below)."""
    table = ast.literal_eval(_module_assignments()["_JOB_RETRIES"])
    assert table == {}, (
        f"these jobs are left with retries: {sorted(table)} — every agent here "
        "writes mail/Drive/DB state, so a blind retry is a duplicate risk"
    )


def test_retries_come_from_the_table_not_a_literal():
    """A bare `max_retries=1` would silently bypass the table."""
    assert "max_retries=1," not in SRC
    assert "_JOB_RETRIES.get(" in SRC


def test_every_nonzero_retry_carries_a_reason():
    """Forward-looking: a job left above 0 must say WHY on its own line."""
    table = ast.literal_eval(_module_assignments()["_JOB_RETRIES"])
    block = SRC[SRC.index("_JOB_RETRIES: dict"):]
    block = block[:block.index("\n\n")]
    for name, retries in table.items():
        if not retries:
            continue
        line = next((ln for ln in block.splitlines() if f'"{name}"' in ln), "")
        assert "#" in line, (
            f"{name} is left at {retries} retries with no reason comment on its "
            "line — write down why a retry is safe for this job"
        )
