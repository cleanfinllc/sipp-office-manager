"""E2 — the agent wrapper must drain both pipes, echo stderr, keep a useful tail.

Three defects in `agents/base_agent.py::_run_script`, all from the same shape:

  * it drained stdout to EOF before reading stderr. Once the child writes more
    than the stderr pipe buffer (~64 KB on Linux) the child blocks on a full
    stderr pipe while the parent waits on stdout — a deadlock that hangs until
    `timeout` and is recorded rc=-1;
  * it never echoed stderr. The agents log via structlog to STDERR as JSON, so
    Cloud Logging held only the wrapper banners;
  * `core/run_history.py` kept stderr[-500:]. Run #1895's whole stored record
    was 516 characters.
"""
from __future__ import annotations

import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _agent(tmp_path, script):
    from agents.base_agent import BaseAgent

    class _A(BaseAgent):
        key = "pipe_test"
        name = "Pipe Test"

        def build_args(self, params):
            return []

    return _A({"project_path": str(tmp_path), "script": script.name})


def test_a_chatty_stderr_does_not_deadlock(tmp_path):
    """200 KB to stderr, then a little stdout — the deadlock shape."""
    script = tmp_path / "chatty.py"
    script.write_text(
        "import sys\n"
        "sys.stderr.write('E' * 200000)\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write('hello stdout\\n')\n"
        "sys.stdout.flush()\n"
    )
    agent = _agent(tmp_path, script)
    box = {}

    def _run():
        box["r"] = agent._run_script(script, [], timeout=30)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=20)
    assert not t.is_alive(), (
        "the run deadlocked: draining stdout before stderr blocks once the "
        "child fills the stderr pipe (~64 KB)"
    )
    res = box["r"]
    assert res.returncode == 0
    assert "hello stdout" in res.stdout
    assert res.stderr.count("E") == 200000, "all of stderr must be captured"


def test_stderr_is_echoed_to_the_console(tmp_path, capsys):
    """The agents log to stderr; it has to reach Cloud Logging."""
    script = tmp_path / "noisy.py"
    script.write_text("import sys\nsys.stderr.write('STRUCTLOG-LINE\\n')\n")
    agent = _agent(tmp_path, script)
    agent._run_script(script, [], timeout=30)
    captured = capsys.readouterr()
    assert "STRUCTLOG-LINE" in captured.err, (
        "stderr was captured but never echoed, so a Cloud Run run's own log "
        "lines never reached Cloud Logging"
    )


def test_finish_run_keeps_a_useful_tail(monkeypatch):
    """runs.*_tail are TEXT, so the slices can grow without a schema change."""
    from core.run_history import RunHistory

    recorded = {}

    class _Conn:
        def execute(self, sql, params=None):
            recorded["params"] = params

        def commit(self):
            pass

        def close(self):
            pass

    rh = RunHistory()
    monkeypatch.setattr(rh, "_connect", lambda: _Conn())
    rh.finish_run(1, 0, "O" * 20000, "E" * 20000, 1.0)
    params = recorded["params"]
    stdout_tail, stderr_tail = params[4], params[5]
    assert len(stdout_tail) == 8000, "the old stdout tail was 2000"
    assert len(stderr_tail) == 8000, (
        "the old stderr tail was 500 — run #1895's whole record was 516 chars"
    )
    assert stderr_tail == "E" * 8000
