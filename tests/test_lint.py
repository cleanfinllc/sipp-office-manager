"""Guard: the codebase stays ruff-clean (config in pyproject.toml).

The enforced set is ruff's default (E4/E7/E9/F) minus the legacy-debt ignores
listed in pyproject.toml. F821 (undefined names) and E9 (syntax errors) found
4 real bugs on first run (2026-06-12) — this test keeps them at zero.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_ruff_clean():
    ruff = shutil.which("ruff")
    if not ruff:
        pytest.skip("ruff not installed (pip install -r requirements-dev.txt)")
    res = subprocess.run([ruff, "check", "."], cwd=ROOT,
                         capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, f"ruff violations:\n{res.stdout[-4000:]}"
