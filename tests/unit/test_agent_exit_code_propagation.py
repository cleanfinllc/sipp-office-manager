"""The weekly O&M wrapper must not swallow a failing sub-step's exit code.

CLAUDE.md ("Agent Exit Codes Must Propagate") says the ``om_weekly`` wrapper's
swallowed ``fetch-qbo-costs`` exit was fixed in ``1ded5d5`` and names this file.
The file did not exist, and the defect was still there: ``run_step`` for step 0
was called and its result thrown away, and the process exit code looked only at
the report step. ``qbo-creds.json not found`` therefore produced rc=0 on every
weekly run while the report shipped with stale cost data.

Fixtures are the real shape: ``run_step`` returns the subprocess return code, and
``_exit_code(results)`` maps per-step codes (the ``run-ap-checker.py`` pattern).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "run-weekly-report.py"


@pytest.fixture(scope="module")
def wr():
    return load_script(SCRIPT, "run_weekly_report_under_test")


# ── the mapping ─────────────────────────────────────────────────────────────

def test_all_steps_ok_exits_zero(wr):
    assert wr._exit_code({"qbo": 0, "invoice_scan": 0, "report": 0}) == 0


def test_failed_qbo_step_is_not_a_clean_exit(wr):
    """The defect: report ok, QBO step failed -> used to be 0."""
    assert wr._exit_code({"qbo": 1, "invoice_scan": 0, "report": 0}) == 2


def test_failed_invoice_scan_is_degraded(wr):
    assert wr._exit_code({"qbo": 0, "invoice_scan": 2, "report": 0}) == 2


def test_failed_report_is_a_crash(wr):
    assert wr._exit_code({"qbo": 0, "report": 1}) == 1
    assert wr._exit_code({"qbo": 1, "report": 1}) == 1


def test_skipped_steps_do_not_degrade(wr):
    """--skip-qbo / --skip-invoice-scan leave the step out of the results."""
    assert wr._exit_code({"report": 0}) == 0


def test_a_missing_report_result_is_not_success(wr):
    assert wr._exit_code({"qbo": 0}) == 1


# ── the process: drive main() with the sub-steps stubbed ────────────────────

def _drive(wr, monkeypatch, rcs, argv):
    """Run main() with run_step returning canned codes; capture each command."""
    calls = []

    def fake_run_step(label, cmd, warn_on_fail=False, env=None):
        key = ("qbo" if "fetch-qbo-costs" in " ".join(cmd)
               else "invoice_scan" if "fetch-new-invoices" in " ".join(cmd)
               else "report")
        calls.append((key, list(cmd)))
        return rcs[key]

    monkeypatch.setattr(wr, "run_step", fake_run_step)
    monkeypatch.setattr(wr, "setup_logging", lambda config: "/dev/null")
    monkeypatch.setattr(sys, "argv", ["run-weekly-report.py", *argv])
    with pytest.raises(SystemExit) as exc:
        wr.main()
    return exc.value.code, dict(calls)


def test_process_exits_2_and_report_carries_stale_banner_when_qbo_fails(wr, monkeypatch, capsys):
    code, cmds = _drive(wr, monkeypatch, {"qbo": 1, "invoice_scan": 0, "report": 0}, [])
    assert code == 2
    report_cmd = cmds["report"]            # the report is still built
    banner = report_cmd[report_cmd.index("--banner") + 1]
    assert "QBO costs STALE" in banner
    out = capsys.readouterr().out
    assert "step 'qbo' exited 1" in out    # stdout is all the reviewing LLM sees
    assert "Exit codes: 0 =" in out


def test_process_exits_0_when_everything_succeeds(wr, monkeypatch):
    code, cmds = _drive(wr, monkeypatch, {"qbo": 0, "invoice_scan": 0, "report": 0}, [])
    assert code == 0
    assert "--banner" not in cmds["report"]


def test_report_failure_exits_1(wr, monkeypatch):
    code, _ = _drive(wr, monkeypatch, {"qbo": 0, "invoice_scan": 0, "report": 1}, [])
    assert code == 1


# ── --dry-run reaches every step (WS3 item 2, weekly-report bullet) ─────────

def test_dry_run_is_forwarded_to_every_step(wr, monkeypatch):
    """Steps 0 and 0a used to run live under --dry-run (QBO upserts, alias writes)."""
    _, cmds = _drive(wr, monkeypatch, {"qbo": 0, "invoice_scan": 0, "report": 0}, ["--dry-run"])
    for step in ("qbo", "invoice_scan", "report"):
        assert "--dry-run" in cmds[step], f"--dry-run not forwarded to {step}"


def test_no_dry_run_means_no_flag(wr, monkeypatch):
    _, cmds = _drive(wr, monkeypatch, {"qbo": 0, "invoice_scan": 0, "report": 0}, [])
    for step in ("qbo", "invoice_scan", "report"):
        assert "--dry-run" not in cmds[step]
