"""The jobs image must contain every module the sipp-autotest job executes.

`.dockerignore` excludes tests/ wholesale, and the first cloud execution of
sipp-autotest died on `No module named 'tests.autonomous'` while every unit
test passed on the host — the same class as the `infra/` exclusion CLAUDE.md
documents (`ModuleNotFoundError` is a container-only failure by construction).
This pins the re-inclusions, and pins the re-exclusion of local run products
(artifacts/screenshots are tenant data and must not ship in the image).

The matcher implements the dockerignore rule that decides these paths:
last matching pattern wins, `!` re-includes, a dir pattern matches its subtree.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _patterns() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]


def _excluded(path: str) -> bool:
    verdict = False  # not mentioned → included
    for pat in _patterns():
        negate = pat.startswith("!")
        if negate:
            pat = pat[1:]
        p = pat.rstrip("/")
        if path == p or path.startswith(p + "/"):
            verdict = not negate
    return verdict


MUST_SHIP = [
    "tests/__init__.py",
    "tests/capabilities.py",
    "tests/cloud_auth.py",
    "tests/autonomous/__init__.py",
    "tests/autonomous/orchestrator/__main__.py",
    "tests/autonomous/orchestrator/loop.py",
    "tests/autonomous/tools/telemetry.py",
    "tests/autonomous/scenarios/finance-dscr.yaml",
]

MUST_NOT_SHIP = [
    "tests/unit/test_orchestrator_decision.py",
    "tests/integration/test_api_chat.py",
    "tests/autonomous/artifacts/auto-x/shot.png",
    "tests/autonomous/findings/auto-x.jsonl",
    "tests/autonomous/reports/loop-1-results.md",
]


def test_the_agent_modules_ship_in_the_image():
    missing = [p for p in MUST_SHIP if _excluded(p)]
    assert not missing, (
        f".dockerignore excludes modules the sipp-autotest job executes: "
        f"{missing} — the job dies on ModuleNotFoundError in the container "
        f"while every host-side test passes"
    )


def test_local_run_products_stay_out_of_the_image():
    leaked = [p for p in MUST_NOT_SHIP if not _excluded(p)]
    assert not leaked, (
        f".dockerignore ships local run products into the image: {leaked} — "
        f"screenshots and findings are tenant data"
    )
