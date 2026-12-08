"""Per-task model + thinking-level config, and the single Gemini request path.

Pins the contract the refactor introduced:
  - task_settings() precedence (task > legacy field > default task > gemini_model)
  - resolve_thinking_level() never sends a level a model rejects (3.8 Flash has
    no "minimal"; unknown models get none)
  - the backend NEVER sends temperature/top_p/top_k (ignored on Gemini 3.x) and
    always attaches the thinking config + logs usage
  - malformed JSON is re-asked exactly once
  - gemini_helper's task path does not mutate the shared client's model
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.llm_client import LLMClient, LLMConfig, _GeminiBackend, resolve_thinking_level


# ── task_settings ──────────────────────────────────────────────────────────────

class TestTaskSettings:
    def test_task_overrides_model_and_level(self):
        c = LLMConfig(gemini_model="m-default",
                      tasks={"default": {"thinking_level": "minimal"},
                             "review": {"model": "m-review", "thinking_level": "low"}})
        assert c.task_settings("review") == ("m-review", "low")

    def test_missing_task_falls_back_to_default_task_and_gemini_model(self):
        c = LLMConfig(gemini_model="m-default",
                      tasks={"default": {"thinking_level": "minimal"}})
        assert c.task_settings("anything") == ("m-default", "minimal")

    def test_task_without_level_inherits_the_default_level(self):
        c = LLMConfig(gemini_model="m", tasks={"default": {"thinking_level": "low"},
                                               "x": {"model": "m-x"}})
        assert c.task_settings("x") == ("m-x", "low")

    def test_explicit_empty_level_means_none(self):
        c = LLMConfig(gemini_model="m", tasks={"default": {"thinking_level": "low"},
                                               "x": {"thinking_level": ""}})
        assert c.task_settings("x") == ("m", "")

    def test_legacy_sql_and_summary_fields_still_work_but_tasks_win(self):
        c = LLMConfig(gemini_model="m", sql_model="legacy-sql", summary_model="legacy-sum",
                      tasks={"sql": {"model": "task-sql"}})
        assert c.task_settings("sql")[0] == "task-sql"
        assert c.task_settings("summary")[0] == "legacy-sum"

    def test_no_tasks_is_the_pre_task_behaviour(self):
        assert LLMConfig(gemini_model="m").task_settings("routing") == ("m", "")


# ── thinking level resolution ──────────────────────────────────────────────────

class TestResolveThinkingLevel:
    def test_supported_level_passes_through(self):
        assert resolve_thinking_level("gemini-3.8-flash", "medium") == "medium"
        assert resolve_thinking_level("gemini-3.5-flash-lite", "minimal") == "minimal"

    def test_minimal_is_raised_to_low_where_unsupported(self):
        assert resolve_thinking_level("gemini-3.8-flash", "minimal") == "low"

    def test_unknown_or_2x_models_get_nothing(self):
        assert resolve_thinking_level("gemini-2.5-flash", "low") is None
        assert resolve_thinking_level("gemini-9.9-flash", "low") is None

    def test_empty_level_gets_nothing(self):
        assert resolve_thinking_level("gemini-3.8-flash", "") is None

    def test_case_is_ignored(self):
        assert resolve_thinking_level("gemini-3.8-flash", "LOW") == "low"


# ── the backend's single request path ──────────────────────────────────────────

class _FakeTypes:
    class ThinkingConfig:
        def __init__(self, **kw):
            self.kw = kw

    class GenerateContentConfig:
        def __init__(self, **kw):
            self.kw = kw


def _backend(model="gemini-3.8-flash", level="low", replies=None):
    b = _GeminiBackend.__new__(_GeminiBackend)
    b.model, b.thinking_level, b.task, b.last_usage = model, level, "t", {}
    b._types = _FakeTypes
    replies = list(replies or ['{"ok": true}'])
    calls = []

    def generate_content(model, config, contents):
        calls.append(config.kw)
        text = replies.pop(0)
        return SimpleNamespace(text=text, usage_metadata=SimpleNamespace(
            prompt_token_count=10, candidates_token_count=5, thoughts_token_count=7))

    b._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    return b, calls


class TestBackendRequestPath:
    @pytest.mark.parametrize("call", ["_generate", "generate_structured", "generate_text"])
    def test_never_sends_a_sampling_parameter(self, call):
        b, calls = _backend()
        if call == "generate_structured":
            b.generate_structured("s", "u", {"type": "object"})
        elif call == "generate_text":
            b.generate_text("s", "u")
        else:
            b._generate("s", "u")
        for kw in calls:
            assert not {"temperature", "top_p", "top_k"} & set(kw)

    def test_thinking_config_is_attached_and_clamped(self):
        b, calls = _backend(model="gemini-3.8-flash", level="minimal")
        b._generate("s", "u")
        assert calls[0]["thinking_config"].kw == {"thinking_level": "low"}

    def test_no_thinking_config_for_a_model_without_levels(self):
        b, calls = _backend(model="gemini-2.5-flash", level="low")
        b._generate("s", "u")
        assert "thinking_config" not in calls[0]

    def test_usage_is_recorded_per_call(self):
        b, _ = _backend()
        b._generate("s", "u")
        assert b.last_usage == {"task": "t", "model": "gemini-3.8-flash",
                                "thinking_level": "low", "prompt_tokens": 10,
                                "output_tokens": 5, "thought_tokens": 7}

    def test_malformed_json_is_retried_exactly_once(self):
        b, calls = _backend(replies=['{"ok": tru', '{"ok": true}'])
        assert b._generate("s", "u") == {"ok": True}
        assert len(calls) == 2

    def test_two_malformed_replies_raise(self):
        b, calls = _backend(replies=['{"a":', '{"b":'])
        with pytest.raises(json.JSONDecodeError):
            b._generate("s", "u")
        assert len(calls) == 2


# ── client + helper wiring ─────────────────────────────────────────────────────

class TestClientTaskRouting:
    def _client(self, monkeypatch):
        made = []

        def fake_make(self, model, thinking_level="", task=""):
            be = MagicMock(model=model, thinking_level=thinking_level, task=task)
            made.append((model, thinking_level, task))
            return be

        monkeypatch.setattr(LLMClient, "_make_backend", fake_make)
        cfg = LLMConfig(gemini_model="lite",
                        tasks={"default": {"thinking_level": "minimal"},
                               "review": {"model": "big", "thinking_level": "low"}})
        return LLMClient(cfg), made

    def test_default_backend_uses_default_task(self, monkeypatch):
        client, made = self._client(monkeypatch)
        assert made[0] == ("lite", "minimal", "default")

    def test_task_backend_is_built_once_and_cached(self, monkeypatch):
        client, made = self._client(monkeypatch)
        a = client._backend_for("review")
        b = client._backend_for("review")
        assert a is b
        assert [m for m in made if m[2] == "review"] == [("big", "low", "review")]

    def test_review_output_uses_the_review_task(self, monkeypatch):
        client, _ = self._client(monkeypatch)
        be = client._backend_for("review")
        be._generate.return_value = {"approved": True, "notes": "ok"}
        assert client.review_output("out")["approved"] is True
        be._generate.assert_called_once()
        client._backend._generate.assert_not_called()

    def test_explicit_model_override_keeps_the_tasks_thinking_level(self, monkeypatch):
        client, made = self._client(monkeypatch)
        client._resolve_backend("custom", "review")
        assert made[-1][:2] == ("custom", "low")


class TestHelperTaskPath:
    def test_task_call_does_not_mutate_the_shared_client_model(self, monkeypatch):
        import core.gemini_helper as gh
        client = MagicMock()
        client._backend.model = "lite"
        seen = {}

        def call_json(system, user, task=None):
            seen["task"], seen["model_during"] = task, client._backend.model
            return {"ok": 1}

        client._call_json = call_json
        monkeypatch.setattr(gh, "_get_client", lambda: client)
        assert gh.call_gemini_json("s", "u", task="covenants") == {"ok": 1}
        assert seen == {"task": "covenants", "model_during": "lite"}
        assert client._backend.model == "lite"
