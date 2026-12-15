"""The dashboard run popup is a viewer, not the agent's lifetime.

`_stream_local` used to run the agent inline in the SSE generator and SIGKILL it
on GeneratorExit — which Flask raises the moment the HTTP stream is cancelled.
Cancelling is easy and accidental: the ✕ button, a stray click on the modal
backdrop, a page reload. Run #943 died that way 95s into an AR reconciliation,
after Step 1 had already written five July-2026 invoices, and was recorded
rc=-1 "client disconnected" and reviewed as a HIGH-risk failure.

Halfway through an agent's writes is the worst possible moment to stop it, so
the subprocess is now owned by a background thread and always runs to
completion.
"""
from __future__ import annotations

import textwrap
import threading

import pytest

from dashboard import app
from dashboard import state as dashboard_state


@pytest.fixture
def agent_script(tmp_path):
    """A script that prints, pauses, prints again — long enough to disconnect mid-run.

    Two directories deep because _stream_local runs it with
    cwd = script_path.parent.parent, mirroring modules/<agent>/scripts/<x>.py.
    """
    scripts = tmp_path / "fake-agent" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "run.py"
    script.write_text(textwrap.dedent("""
        import sys, time
        print("first-line", flush=True)
        time.sleep(1.5)
        print("last-line", flush=True)
        sys.exit(0)
    """))
    return script


@pytest.fixture
def recorder(monkeypatch):
    """Capture finish_run without touching the runs table or the LLM."""
    state: dict = {}
    finished = threading.Event()

    class _FakeHistory:
        def start_run(self, **kwargs):
            return 987654

        def finish_run(self, **kwargs):
            state.update(kwargs)
            finished.set()

    class _FakeSupervisor:
        def __init__(self, *args, **kwargs):
            pass

        def review(self, **kwargs):
            state["reviewed"] = True

    # _stream_local lives in dashboard.state (A1) and reads its `history`
    # global from that module — patch it there, not on dashboard.app.
    monkeypatch.setattr(dashboard_state, "history", _FakeHistory())
    monkeypatch.setattr("core.supervisor.Supervisor", _FakeSupervisor)
    monkeypatch.setattr("core.llm_client.LLMClient", lambda *a, **k: object())
    state["_finished"] = finished
    return state


def test_disconnect_does_not_kill_the_agent(agent_script, recorder):
    """Close the stream after one line; the agent must still finish and record rc=0."""
    stream = app._stream_local("fake_agent", agent_script, [])

    assert next(stream).strip() == "data: first-line"

    # Exactly what Flask does to the generator when the client goes away.
    stream.close()

    assert recorder["_finished"].wait(30), "agent never finished after the viewer left"
    assert recorder["returncode"] == 0, f"agent was killed: rc={recorder['returncode']}"
    assert "last-line" in recorder["stdout"], \
        "output after the disconnect was lost — the agent was cut short"
    assert "client disconnected" not in (recorder.get("stderr") or "")


def test_full_stream_reports_done_and_records_result(agent_script, recorder):
    lines = list(app._stream_local("fake_agent", agent_script, []))

    assert lines[-1].strip() == "data: [DONE]"
    payload = [ln.strip()[len("data: "):] for ln in lines[:-1]]
    assert payload == ["first-line", "last-line"]

    assert recorder["_finished"].wait(10)
    assert recorder["returncode"] == 0
    assert recorder.get("reviewed") is True, "supervisor review did not run"


def test_failing_agent_records_its_own_returncode(tmp_path, recorder):
    scripts = tmp_path / "fake-agent" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "boom.py"
    script.write_text("import sys\nprint('partial work', flush=True)\nsys.exit(3)\n")

    lines = list(app._stream_local("fake_agent", script, []))

    assert "data: partial work" in [ln.strip() for ln in lines]
    assert recorder["_finished"].wait(10)
    # 3, not the blanket -1 the old disconnect path stamped on everything.
    assert recorder["returncode"] == 3
