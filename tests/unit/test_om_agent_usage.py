"""Token usage reaches agent_runs, the CLI line and the eval (it was always 0)."""
from __future__ import annotations

from core.om_agent import graph
from core.om_agent.graph import _add_usage, default_llm, run_case
from core.om_case.case_file import CaseFile


def _case():
    c = CaseFile(incident_id=1)
    c.ticket = {"incident_id": 1, "status": "DISPATCHED", "ae_site_name": "S",
                "detected_at": "2026-09-01T08:00:00"}
    return c


class Recorder:
    """A fake model that reports usage per call, as ``default_llm`` does."""

    def __init__(self):
        self.calls = []

    def __call__(self, *, system, user, task=None):
        self.calls.append(task)
        if 'Return {"tools"' in user:
            if len(self.calls) == 1:
                return {"tools": [{"name": "get_vendor_sla", "args": {}}],
                        "_usage": {"prompt_tokens": 100, "output_tokens": 10,
                                   "thought_tokens": 5, "model": "m"}}
            return {"tools": [], "_usage": {"prompt_tokens": 100, "output_tokens": 1}}
        return {"actions": [{"action": "no_action", "args": {"reason": "q"}}],
                "_usage": {"prompt_tokens": 200, "output_tokens": 20,
                           "thought_tokens": 7, "model": "m"}}


def test_investigate_and_decide_usage_are_summed_and_use_the_om_agent_task():
    rec = Recorder()
    result = run_case(case=_case(), conn=None, config={
        "enabled": True, "default_mode": "shadow", "modes": {},
        "max_tool_steps": 3}, llm=rec, dry_run=True)
    assert set(rec.calls) == {"om_agent"}, rec.calls
    assert result.usage["prompt_tokens"] == 400
    assert result.usage["output_tokens"] == 31
    assert result.usage["thought_tokens"] == 12
    assert result.usage["model"] == "m"


def test_add_usage_ignores_missing_fields():
    assert _add_usage({}, {"prompt_tokens": 3}) == {
        "prompt_tokens": 3, "output_tokens": 0, "thought_tokens": 0}


def test_default_llm_attaches_the_usage_the_backend_recorded(monkeypatch):
    import core.gemini_helper as gh

    def fake(system, user, task=None):
        return {"actions": []}, {"prompt_tokens": 9, "output_tokens": 2, "model": "x"}

    monkeypatch.setattr(gh, "call_gemini_json_with_usage", fake)
    out = default_llm(system="s", user="u")
    assert out["_usage"]["prompt_tokens"] == 9 and out["actions"] == []
    assert graph.default_llm is default_llm


def test_with_usage_never_reports_a_previous_calls_numbers(monkeypatch):
    import core.gemini_helper as gh

    class Backend:
        last_usage = {"prompt_tokens": 999}

    class Client:
        _backend = Backend()

        def _resolve_backend(self, model, task):
            return self._backend

    monkeypatch.setattr(gh, "_get_client", lambda: Client())
    monkeypatch.setattr(gh, "call_gemini_json", lambda **kw: None)
    result, usage = gh.call_gemini_json_with_usage("s", "u", task="om_agent")
    assert result is None and usage == {}, "a failed call reported stale usage"
