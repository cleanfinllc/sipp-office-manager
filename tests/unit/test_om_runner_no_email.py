"""``run-om-manager.py --no-email`` must not break the steps (WS3 item 3).

The runner forwarded ``--no-email`` to EVERY step, but steps 1, 2, 3, 6 and 7
define no such argument, so argparse exited 2 in each and the daily pipeline
failed. The forwarding is now derived from each step's own argparse, and the
flag still suppresses the runner's own summary email.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from core.script_flags import long_options

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "run-om-manager.py"


@pytest.fixture()
def runner():
    spec = importlib.util.spec_from_file_location("run_om_manager_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _capture_cmds(runner, monkeypatch, extra):
    cmds = []

    class FakeProc:
        """run_step streams a step's output through Popen (so the emailed Run
        Log has it), not subprocess.run."""
        returncode = 0
        stdout = iter(())

        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen",
                        lambda cmd, **kw: cmds.append(cmd) or FakeProc())
    for name, desc in runner.PIPELINE_SCRIPTS:
        runner.run_step(name, desc, list(extra), dry_run=False)
    return cmds


def test_no_email_reaches_exactly_the_steps_that_define_it(runner, monkeypatch):
    cmds = _capture_cmds(runner, monkeypatch, ["--no-email"])
    assert len(cmds) == len(runner.PIPELINE_SCRIPTS)
    for (name, _d), cmd in zip(runner.PIPELINE_SCRIPTS, cmds):
        defines = "--no-email" in long_options(SCRIPT.parent / name)
        assert ("--no-email" in cmd) == defines, (name, cmd)


def test_the_steps_that_lack_it_exist(runner):
    """Guard the derivation: if every step defined --no-email the test above
    would pass without exercising the filter."""
    lacking = [n for n, _d in runner.PIPELINE_SCRIPTS
               if "--no-email" not in long_options(SCRIPT.parent / n)]
    assert {"1-parse-alsoEnergy.py", "2-triage.py", "3-dispatch.py"} <= set(lacking)


def test_dry_run_still_goes_to_every_step(runner, monkeypatch):
    cmds = []

    class FakeProc:
        """run_step streams a step's output through Popen (so the emailed Run
        Log has it), not subprocess.run."""
        returncode = 0
        stdout = iter(())

        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen",
                        lambda cmd, **kw: cmds.append(cmd) or FakeProc())
    for name, desc in runner.PIPELINE_SCRIPTS:
        runner.run_step(name, desc, [], dry_run=True)
    assert all("--dry-run" in c for c in cmds)


@pytest.mark.parametrize("no_email", [True, False])
def test_no_email_suppresses_the_summary_email(runner, monkeypatch, tmp_path, no_email):
    cfg = tmp_path / "om-config.json"
    cfg.write_text(json.dumps({"mode": "test", "paths": {"logs_dir": str(tmp_path)}}))
    sent = []
    monkeypatch.setattr(runner, "OM_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(runner, "run_step", lambda *a, **k: True)
    monkeypatch.setattr(runner, "_send_summary_email", lambda *a, **k: sent.append(1))
    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda *a, **k: type("C", (), {"close": lambda s: None})())
    monkeypatch.setattr(sys, "argv", ["run-om-manager.py"] + (["--no-email"] if no_email else []))
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 0
    assert bool(sent) is (not no_email)
