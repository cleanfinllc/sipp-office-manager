"""BankDownloaderAgent's --month mapping and its validation.

``build_args`` used to emit ``--month``, which ``run-monthly.py`` does not
define — it takes ``--start-date MM-YYYY`` — so the only CLI route to a
specific month (``office_manager.py run bank_downloader --month …``) died with
argparse exit 2.

The flag-parity half of that guard now lives in
``test_dry_run_flag_parity.py``, which derives every wrapper's emitted flags
from office-config and the script's own ``add_argument`` calls (bank_downloader
is a static appender). What remains here is the behaviour a derivation cannot
see: the mapping itself, and how an invalid value is surfaced.
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


class TestBuildArgs:
    @pytest.fixture(scope="class")
    def build(self):
        from agents.bank_downloader import BankDownloaderAgent
        return BankDownloaderAgent({
            "name": "Bank Statement Downloader",
            "project_path": "modules/bank-downloader",
            "script": "scripts/run-monthly.py",
        }).build_args

    def test_month_maps_to_mm_yyyy_start_date(self, build):
        """run-monthly.py's parse_month_range splits MM-YYYY; the house
        convention for --month is YYYY-MM."""
        assert build({"--month": "2026-07"}) == ["--start-date", "07-2026"]

    @pytest.mark.parametrize("bad", ["2026-13", "2026-00", "07-2026", "2026-7", "july"])
    def test_invalid_month_is_rejected(self, build, bad):
        from agents.base_agent import InvalidParams
        with pytest.raises(InvalidParams, match="--month must be YYYY-MM"):
            build({"--month": bad})

    def test_other_flags_are_unchanged(self, build):
        assert build({"--bank": "bank_3", "--download-only": True}) == \
            ["--bank", "bank_3", "--download-only"]

    def test_no_params_is_a_full_run(self, build):
        assert build({}) == []


def test_invalid_month_is_a_failed_run_result_not_a_traceback():
    """BaseAgent.run called build_args unguarded, so a ValueError escaped
    office_manager.run() as a raw traceback and no run result was recorded.
    It now mirrors validate_environment: rc=1 with \"Validation failed: …\"."""
    from agents.bank_downloader import BankDownloaderAgent
    agent = BankDownloaderAgent({
        "name": "Bank Statement Downloader",
        "project_path": str(ROOT / "modules" / "bank-downloader"),
        "script": "scripts/run-monthly.py",
    })
    result = agent.run(params={"--month": "2026-13"})
    assert result.returncode == 1
    assert "Validation failed" in result.stderr
    assert "--month must be YYYY-MM" in result.stderr



def test_a_bare_value_error_from_build_args_is_not_relabelled_as_bad_input():
    """run() catches InvalidParams only. A plain ValueError is a programming
    error in the wrapper; swallowing it as "Validation failed" would hide a bug
    in any of the ~20 other wrappers behind an rc=1 that reads like user error."""
    from agents.bank_downloader import BankDownloaderAgent

    class _Buggy(BankDownloaderAgent):
        def build_args(self, params):
            raise ValueError("int() argument must be a string")

    agent = _Buggy({
        "name": "Bank Statement Downloader",
        "project_path": str(ROOT / "modules" / "bank-downloader"),
        "script": "scripts/run-monthly.py",
    })
    with pytest.raises(ValueError, match="int\\(\\) argument"):
        agent.run(params={})
