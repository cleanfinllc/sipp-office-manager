"""Lender packager: an indicative reading is a warning, never a covenant failure.

PR #70 review finding 1. The packager selected `breach` only and emitted
`pass=(breach is False)`; the monitor stores breach=True even when
indicative=True (monthly reading below an annual covenant), so an indicative
shortfall reached the lender report as a failure. `_pass_state` is the pure
three-state transform the row-shaping uses — tested behaviourally, no DB.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def pack():
    spec = importlib.util.spec_from_file_location(
        "_lender_packager",
        ROOT / "modules" / "lender-packager" / "scripts" / "run_lender_packager.py",
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_lender_packager"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_pass_state_is_four_state(pack):
    """WS11-9 / Q4: a monthly row on a non-monthly covenant is an INDICATOR for
    pass and fail alike; no covenant or an uncomputed month is UNASSESSED."""
    assert pack._pass_state(breach=False, indicative=False) == "pass"
    assert pack._pass_state(breach=False, indicative=True) == "indicative"
    assert pack._pass_state(breach=True, indicative=False) == "fail"
    assert pack._pass_state(breach=True, indicative=True) == "indicative"
    assert pack._pass_state(False, False, has_covenant=False) == "unassessed"
    assert pack._pass_state(None, False) == "unassessed"


def test_shaping_uses_pass_state_and_selects_freq(pack):
    src = (ROOT / "modules" / "lender-packager" / "scripts"
           / "run_lender_packager.py").read_text()
    assert "_pass_state(r[\"breach\"], r[\"indicative\"]," in src
    assert "measurement_freq" in src
    assert "indicative" in src