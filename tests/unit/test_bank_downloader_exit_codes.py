"""bank_downloader: the run can no longer say COMPLETED with nothing done.

Pins WS7 items 9-10:

* download-statements exits 3 when any attempt failed; rename-statements exits
  4 when it left files it could not identify; run-monthly still files what did
  download (Step 2 runs after a 3) and exits with the worst code.
* the summary subject is built from counts, and a run that handled zero
  statements is not "COMPLETED".
* ``_record_download_attempt`` returns its pooled connection on a failed INSERT.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "bank-downloader" / "scripts"

# What the scripts really print (download-statements.py / rename-statements.py).
STEP1_OK = (
    "  All done  --  2 file(s) downloaded to /staging\n"
    "    ✓  SunWestBank_Statement_Entity1_1234_October_2026.pdf\n"
    "    ✓  FMBank_Statement_Entity2_5678_October_2026.pdf\n"
)
STEP1_FAILED = STEP1_OK + (
    "\n  Failed attempts: 1\n"
    "    ✗  Bluevine *9012 2026-10: login timed out\n"
)
STEP2_OK = "  ✓ Renamed & moved : 2\n  ⊘ Already filed    : 0\n  ✗ Skipped          : 0\n"
STEP2_SKIPPED = "  ✓ Renamed & moved : 1\n  ⊘ Already filed    : 0\n  ✗ Skipped          : 1\n"


@pytest.fixture(scope="module")
def rm():
    return load_script(SCRIPTS / "run-monthly.py", "_run_monthly_t")


def test_zero_statements_is_not_completed(rm):
    counts = rm.run_counts("  All done  --  0 file(s) downloaded to /staging\n", "")
    assert rm.run_status(False, 0, 0, counts) == "NO STATEMENTS"
    assert "[NO STATEMENTS]" in rm.run_subject("10-2026", False, "NO STATEMENTS", counts)


def test_clean_run_is_completed_and_subject_carries_counts(rm):
    counts = rm.run_counts(STEP1_OK, STEP2_OK)
    assert counts == {"downloaded": 2, "failed": 0, "filed": 2, "unfiled": 0}
    status = rm.run_status(False, 0, 0, counts)
    assert status == "COMPLETED"
    assert rm.run_subject("10-2026", False, status, counts) == \
        "Bank Downloader — 10-2026 — 2 downloaded, 0 failed, 2 filed, 0 unfiled"


def test_failed_attempt_is_incomplete_not_completed(rm):
    counts = rm.run_counts(STEP1_FAILED, STEP2_OK)
    assert counts["failed"] == 1
    assert rm.run_status(False, 3, 0, counts) == "INCOMPLETE"


def test_unfiled_statement_is_incomplete(rm):
    counts = rm.run_counts(STEP1_OK, STEP2_SKIPPED)
    assert counts["unfiled"] == 1
    assert rm.run_status(False, 0, 4, counts) == "INCOMPLETE"


def test_crash_is_failed_and_dry_run_is_labelled(rm):
    counts = rm.run_counts("", "")
    assert rm.run_status(False, 1, 0, counts) == "FAILED"
    assert rm.run_status(True, 0, 0, counts) == "DRY RUN"


@pytest.mark.parametrize("s1,s2,want", [
    (0, 0, 0), (3, 0, 3), (0, 4, 4), (3, 4, 3), (0, 1, 1), (1, 0, 1),
])
def test_final_exit_code_is_the_worst_of_the_two_steps(rm, s1, s2, want):
    assert rm.final_exit_code(s1, s2) == want


def test_main_continues_to_step_2_after_a_partial_download_failure():
    """Step 1 exiting 3 must not skip filing what did download."""
    src = (SCRIPTS / "run-monthly.py").read_text()
    body = src[src.index("# -- Step 1: Download"):src.index("# -- Step 2: Rename")]
    assert "EXIT_DOWNLOAD_FAILED" in body
    # the early sys.exit lives under `elif step1_rc != 0`, never under rc == 3
    assert "elif step1_rc != 0:" in body


def test_dead_leaky_helpers_are_gone():
    src = (SCRIPTS / "run-monthly.py").read_text()
    assert "def record_download" not in src and "def already_downloaded" not in src


# ── rename-statements ──────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def rename_exit():
    """Compile just the exit-code helper out of the real file (the module itself
    needs a tenant bank-config to import)."""
    tree = ast.parse((SCRIPTS / "rename-statements.py").read_text())
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name == "_exit_code")
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "EXIT_SKIPPED"
                                                  for t in n.targets))]
    ns: dict = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "rename-statements.py", "exec"), ns)
    return ns["_exit_code"]


def test_rename_exit_4_when_files_were_skipped(rename_exit, capsys):
    assert rename_exit(errors=0, skipped=2) == 4
    assert "Exit codes:" in capsys.readouterr().out


def test_rename_errors_outrank_skips_and_clean_is_zero(rename_exit):
    assert rename_exit(errors=1, skipped=3) == 1
    assert rename_exit(errors=0, skipped=0) == 0


# ── download-statements ────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_exit")


@pytest.fixture(autouse=True)
def _clean(ds):
    ds._FAILED_ATTEMPTS.clear()
    yield
    ds._FAILED_ATTEMPTS.clear()


class _Pool:
    def __init__(self):
        self.closed = 0


class _Conn:
    def __init__(self, pool, boom):
        self.pool, self.boom, self.rolled_back, self.committed = pool, boom, False, False

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        # mirrors CompatibleConnection.__exit__: commit/rollback, then close
        if et is None:
            self.committed = True
        else:
            self.rolled_back = True
        self.pool.closed += 1

    def execute(self, *a, **k):
        if self.boom:
            raise RuntimeError("server closed the connection")


def _patch_db(monkeypatch, boom):
    import db.connection as dbc
    pool = _Pool()
    conns = []

    def get(name):
        c = _Conn(pool, boom)
        conns.append(c)
        return c

    monkeypatch.setattr(dbc, "get_connection", get)
    return pool, conns


def test_failed_insert_still_returns_the_connection(ds, monkeypatch):
    pool, conns = _patch_db(monkeypatch, boom=True)
    for i in range(6):  # five leaks used to exhaust the pool
        ds._record_download_attempt("Bank A", "*1234", f"2026-{i + 1:02d}", "failed", "x")
    assert pool.closed == 6 and all(c.rolled_back for c in conns)


def test_good_insert_commits_and_closes(ds, monkeypatch):
    pool, conns = _patch_db(monkeypatch, boom=False)
    ds._record_download_attempt("Bank A", "*1234", "2026-10", "success")
    assert conns[0].committed and pool.closed == 1


def test_exit_code_is_3_after_a_failed_attempt_even_if_db_is_down(ds, monkeypatch):
    _patch_db(monkeypatch, boom=True)
    assert ds._exit_code() == 0
    ds._record_download_attempt("Bank A", "*1234", "2026-10", "failed", "login timed out")
    assert ds._exit_code() == 3


@pytest.mark.parametrize("outcome", ["success", "manual", "manual_only"])
def test_non_failure_outcomes_do_not_change_the_exit_code(ds, monkeypatch, outcome):
    _patch_db(monkeypatch, boom=False)
    ds._record_download_attempt("Bank A", "*1234", "2026-10", outcome)
    assert ds._exit_code() == 0


def test_main_returns_the_exit_code_and_entry_point_exits_with_it():
    tree = ast.parse((SCRIPTS / "download-statements.py").read_text())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    last_return = [n for n in ast.walk(main) if isinstance(n, ast.Return)][-1]
    assert ast.unparse(last_return) == "return _exit_code()"
    assert "sys.exit(main())" in (SCRIPTS / "download-statements.py").read_text()
