"""AR orchestrator exit code (WS9 item 1) and `--dry-run` for AR + PPA (WS3 item 2).

Same family as ``test_ap_checker_exit_code.py``: assert on the mapping and on
the process, never on a constant that agrees with itself.
"""
from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AR_SCRIPTS = ROOT / "modules" / "ar-checker" / "scripts"
PPA_SCRIPTS = ROOT / "modules" / "ppa-invoicing" / "scripts"
AR_RUN = AR_SCRIPTS / "run-ar-check.py"
PPA_RUN = PPA_SCRIPTS / "run-pipeline.py"


@pytest.fixture(scope="module")
def ar_run():
    spec = importlib.util.spec_from_file_location("run_ar_check_exit_under_test", AR_RUN)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(AR_SCRIPTS))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(AR_SCRIPTS))
    return mod


class TestArExitCode:
    def test_clean_run_is_zero(self, ar_run):
        results = {"ppa": {"inserted": 3, "errors": 0},
                   "match": {"matched": 3, "partial": 0, "unmatched": 0}}
        assert ar_run._exit_code(results, had_error=False) == 0

    def test_a_failed_step_is_degraded_not_success(self, ar_run):
        """QBO unreachable / matching crashed: had_error is set, run must exit non-zero."""
        results = {"qbo": {"inserted": 0, "errors": 1},
                   "match": {"matched": 0, "partial": 0, "unmatched": 0}}
        assert ar_run._exit_code(results, had_error=True) == 2

    def test_an_email_that_did_not_send_is_degraded(self, ar_run):
        assert ar_run._exit_code({}, had_error=False, email_failed=True) == 2

    def test_main_result_reaches_sys_exit(self):
        src = AR_RUN.read_text()
        assert "sys.exit(main())" in src
        assert "rc = _exit_code(results, had_error, email_failed)" in src and "return rc" in src

    def test_a_broken_invocation_exits_nonzero(self):
        r = subprocess.run([sys.executable, str(AR_RUN), "--definitely-not-a-flag"],
                           capture_output=True, text=True, timeout=120, cwd=str(AR_SCRIPTS))
        assert r.returncode != 0


class TestDryRunConnection:
    def test_commit_never_persists_and_close_rolls_back(self, ar_run):
        calls = []

        class Real:
            def execute(self, *a):
                calls.append(("execute", a))
                return "cur"

            def commit(self):
                calls.append(("commit",))

            def rollback(self):
                calls.append(("rollback",))

            def close(self):
                calls.append(("close",))

        conn = ar_run.DryRunConnection(Real())
        assert conn.execute("DELETE FROM ar_matches") == "cur"   # reads/writes pass through
        conn.commit()
        conn.commit()
        conn.close()
        names = [c[0] for c in calls]
        assert "commit" not in names, "a dry run must never commit"
        assert names[-2:] == ["rollback", "close"]
        assert conn.commits_suppressed == 2

    def test_rematch_in_a_dry_run_leaves_the_matches_in_place(self, ar_run):
        """--rematch deletes ar_matches and rewrites them: after a dry run (commits
        suppressed, close rolls back) the committed rows must be untouched."""
        import sqlite3
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE ar_matches (invoice_id INTEGER, match_status TEXT)")
        db.execute("INSERT INTO ar_matches VALUES (1, 'matched')")
        db.commit()
        conn = ar_run.DryRunConnection(db)
        conn.execute("DELETE FROM ar_matches")
        conn.commit()                         # what 3-match-ar does after --rematch
        assert db.execute("SELECT COUNT(*) FROM ar_matches").fetchone()[0] == 0  # preview sees it
        conn.rollback()
        assert db.execute("SELECT match_status FROM ar_matches").fetchall() == [("matched",)]


def _reads_dry_run_for_real(path: Path) -> bool:
    """True when ``args.dry_run`` is read somewhere that can change behaviour.

    A read does not count when it only guards a print/log: the original defect was
    ``if args.dry_run: print("[DRY RUN] ... no DB writes")`` and nothing else.
    """
    tree = ast.parse(path.read_text())

    def is_output_call(node: ast.AST) -> bool:
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
            return False
        f = node.value.func
        if isinstance(f, ast.Name):
            return f.id == "print"
        return isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in {"log", "logger"}

    def reads(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Attribute) and n.attr == "dry_run"
                   and isinstance(n.value, ast.Name) and n.value.id == "args"
                   for n in ast.walk(node))

    cosmetic: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.If) and reads(n.test) and not n.orelse and all(is_output_call(b) for b in n.body):
            cosmetic.update(id(x) for x in ast.walk(n.test))
    for n in ast.walk(tree):
        if (isinstance(n, ast.Attribute) and n.attr == "dry_run" and isinstance(n.value, ast.Name)
                and n.value.id == "args" and id(n) not in cosmetic):
            return True
    return False


@pytest.mark.parametrize("script", [AR_RUN, PPA_RUN], ids=lambda p: p.name)
def test_script_defining_dry_run_reads_it_outside_a_print(script):
    src = script.read_text()
    assert '"--dry-run"' in src, f"{script.name} no longer defines --dry-run"
    assert _reads_dry_run_for_real(script), (
        f"{script.name} defines --dry-run but only reads args.dry_run to print a banner")


def test_the_derived_check_catches_the_original_defect(tmp_path):
    f = tmp_path / "x.py"
    f.write_text("import argparse\np=argparse.ArgumentParser(); p.add_argument('--dry-run', dest='dry_run')\n"
                 "args=p.parse_args()\nif args.dry_run:\n    print('[DRY RUN] no writes')\n")
    assert not _reads_dry_run_for_real(f)
    f.write_text(f.read_text() + "conn = wrap(conn) if args.dry_run else conn\n")
    assert _reads_dry_run_for_real(f)


# ── run-pipeline.py: behaviour, with subprocess.run faked ────────────────────

def _load_pipeline(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["run-pipeline.py", *argv])
    spec = importlib.util.spec_from_file_location("run_pipeline_under_test", PPA_RUN)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(PPA_SCRIPTS))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(PPA_SCRIPTS))
    return mod


def _drive(mod, monkeypatch, rc_by_script):
    cmds, emails = [], []

    class R:
        def __init__(self, rc):
            self.returncode = rc

    def fake_run(cmd, **kw):
        cmds.append(cmd)
        name = Path(cmd[1]).name
        return R(rc_by_script.get(name, 0))

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setattr(mod, "_send_status_email", lambda *a, **k: emails.append(a))
    with pytest.raises(SystemExit) as exc:
        mod.main()
    return cmds, emails, exc.value.code


def _cmd(cmds, script):
    return next(c for c in cmds if Path(c[1]).name == script)


class TestPipelineDryRun:
    def test_dry_run_passes_no_db_to_step_2_and_sends_no_email(self, monkeypatch):
        mod = _load_pipeline(monkeypatch, ["--month", "2026-09", "--dry-run"])
        cmds, emails, code = _drive(mod, monkeypatch, {})
        assert "--no-db" in _cmd(cmds, "2-process-uptime-report.py")
        assert "--dry-run" in _cmd(cmds, "3-download-and-send-invoices.py")
        assert emails == [], "a dry run must not send the status email"
        assert code == 0

    def test_a_real_run_still_writes_and_emails(self, monkeypatch):
        mod = _load_pipeline(monkeypatch, ["--month", "2026-09", "--skip-archive"])
        cmds, emails, code = _drive(mod, monkeypatch, {})
        assert "--no-db" not in _cmd(cmds, "2-process-uptime-report.py")
        assert len(emails) == 1 and code == 0


class TestPipelineDegradedStep3:
    def test_step3_rc2_still_archives_but_the_run_exits_2(self, monkeypatch):
        """Some LLCs undrafted: the others' drafts exist and must still be
        archived, but the run must never be graded a success."""
        mod = _load_pipeline(monkeypatch, ["--month", "2026-09"])
        cmds, emails, code = _drive(mod, monkeypatch, {"3-download-and-send-invoices.py": 2})
        assert any(Path(c[1]).name == "4-archive-invoices.py" for c in cmds)
        assert code == 2
        assert len(emails) == 1

    def test_step3_crash_still_aborts(self, monkeypatch):
        mod = _load_pipeline(monkeypatch, ["--month", "2026-09"])
        cmds, _, code = _drive(mod, monkeypatch, {"3-download-and-send-invoices.py": 1})
        assert not any(Path(c[1]).name == "4-archive-invoices.py" for c in cmds)
        assert code == 3
