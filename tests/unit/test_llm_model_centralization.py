"""A3 — task→model mapping is centralized in LLMConfig (single source of truth).

Originally: model names lived in three places — the LLMConfig default, the
routing orchestrator_model read, and a hardcoded string in the /api/llm status
endpoint — so the endpoint could report a model that was never actually used.
Now every call site names a TASK and LLMConfig.task_settings() answers it:
  - generate_sql runs as the "sql" task, chat as "summary", routing as "routing"
  - the legacy sql_model / summary_model fields still apply when no task sets one
  - /api/llm reports the resolved config, never a hardcoded string
See tests/unit/test_llm_task_config.py for the precedence rules.
"""
from __future__ import annotations

from unittest.mock import MagicMock

from core.llm_client import LLMClient, LLMConfig


def _client(monkeypatch, **cfg_kwargs):
    monkeypatch.setattr(LLMClient, "_make_backend",
                        lambda self, model=None, thinking_level="", task="": MagicMock())
    return LLMClient(LLMConfig(**cfg_kwargs))


class TestModelCentralization:
    def test_generate_sql_runs_as_the_sql_task(self, monkeypatch):
        captured = {}

        def _fake_call(self, system, user, model_override=None, task=None):
            captured["task"], captured["model_override"] = task, model_override
            return "SELECT 1"

        monkeypatch.setattr(LLMClient, "_call_text", _fake_call)
        client = _client(monkeypatch)
        client.generate_sql("how much revenue?", "schema")
        assert captured == {"task": "sql", "model_override": None}

    def test_chat_runs_as_the_summary_task(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            LLMClient, "_call_text",
            lambda self, system, user, model_override=None, task=None:
                captured.setdefault("task", task) or "ok")
        client = _client(monkeypatch)
        client.chat("hello")
        assert captured["task"] == "summary"

    def test_legacy_sql_model_field_resolves_through_the_sql_task(self, monkeypatch):
        client = _client(monkeypatch, gemini_model="m", sql_model="legacy-sql")
        assert client.task_settings("sql")[0] == "legacy-sql"
        assert client.task_settings("routing")[0] == "m"

    def test_llm_config_loads_known_keys_and_ignores_unknown(self, tmp_path):
        import json
        f = tmp_path / "llm.json"
        f.write_text(json.dumps({
            "gemini_model": "m", "sql_model": "s", "summary_model": "t",
            "tasks": {"review": {"model": "r", "thinking_level": "low"}},
            "not_a_field": 1,
        }))
        cfg = LLMConfig.from_config(str(f))
        assert (cfg.gemini_model, cfg.sql_model, cfg.summary_model) == ("m", "s", "t")
        assert cfg.task_settings("review") == ("r", "low")
        assert cfg.task_settings("unlisted")[0] == "m"
