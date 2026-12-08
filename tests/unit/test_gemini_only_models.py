"""Production LLM policy: every model is an approved Gemini model, no third-party
router (OpenRouter) appears in code, config, infra or deploy, and model choice
lives ONLY in the per-task table in config/llm.json.

Derived from the resolved config and the tracked tree rather than restating
values, so the guard cannot agree with a stale copy of itself.
"""
import json
import subprocess
from pathlib import Path

import pytest

from core.config_loader import get_config
from core.llm_client import LLMConfig

ROOT = Path(__file__).resolve().parents[2]
# Approved generative models. Adding one is a deliberate edit to this set.
# Lite only since 2026-11-02: gemini-3.8-flash did not beat it on our tasks and
# its introductory price doubles 2027-01-01.
APPROVED = {"gemini-3.5-flash-lite"}
# Keys that used to carry a model outside the task table. They must stay gone:
# a second source of truth is how a config edit ends up changing nothing.
RETIRED_KEYS = ("ae_chat_model", "orchestrator_model")


def _cfg():
    return LLMConfig.from_config()


def test_default_model_is_approved():
    assert _cfg().gemini_model in APPROVED


def test_every_task_resolves_to_an_approved_model():
    cfg = _cfg()
    for task in sorted({"default", *cfg.tasks}):
        model, _ = cfg.task_settings(task)
        assert model in APPROVED, f"task {task!r} -> {model!r}"


def test_the_expected_tasks_exist():
    assert {"default", "routing", "sql", "summary", "review", "ae_chat",
            "terms_extract", "terms_reconcile", "covenants"} <= set(_cfg().tasks)


def test_every_thinking_level_is_valid_for_its_model():
    from core.llm_client import resolve_thinking_level
    cfg = _cfg()
    for task in sorted({"default", *cfg.tasks}):
        model, level = cfg.task_settings(task)
        if level:
            assert resolve_thinking_level(model, level) == level, (
                f"task {task!r}: {level!r} would be rewritten or dropped for {model}")


@pytest.mark.parametrize("key", RETIRED_KEYS)
def test_retired_model_keys_stay_retired(key):
    assert key not in get_config("llm")


def test_autotest_provider_is_gemini_and_model_approved():
    llm = get_config("llm")
    assert llm.get("autotest_llm_provider") in ("gemini", "google")
    assert llm.get("autotest_llm_model") in APPROVED


def test_no_openrouter_in_tracked_code_or_config():
    out = subprocess.run(
        ["git", "grep", "-l", "-i", "openrouter", "--", "*.py", "*.json", "*.sh",
         "*.yml", "*.yaml", "*.example", "*.toml", ":!tests/unit/test_gemini_only_models.py"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert out.stdout.strip() == "", f"OpenRouter reference(s) found:\n{out.stdout}"


def test_no_literal_model_string_outside_the_config_and_the_resolver():
    """Call sites ask for a TASK; only llm.json, LLMConfig's default and the
    thinking-level table may spell a model name."""
    out = subprocess.run(
        ["git", "grep", "-n", "-E", r"gemini-[0-9]+(\.[0-9]+)?-(flash|pro)[a-z0-9.-]*",
         "--", "*.py", ":!tests/**", ":!docs/**", ":!core/llm_client.py",
         ":!migrations/**"],
        cwd=ROOT, capture_output=True, text=True,
    )
    offenders = [l for l in out.stdout.splitlines() if "#" not in l.split(":", 2)[-1][:1]]
    # Comments/docstrings that merely mention a model are fine; assignments are not.
    bad = [l for l in offenders if ('="gemini' in l.replace(" ", "")
                                    or "='gemini" in l.replace(" ", ""))]
    assert not bad, "hardcoded model string(s):\n" + "\n".join(bad)


def test_orchestrator_refuses_a_non_gemini_provider(tmp_path, monkeypatch):
    from tests.autonomous.orchestrator import rca

    bad = tmp_path / "llm.json"
    bad.write_text(json.dumps({
        "gemini_model": "gemini-3.5-flash-lite",
        "autotest_llm_provider": "someother",
        "autotest_llm_model": "someother/model",
    }))
    monkeypatch.setattr("core.config_loader.config_path", lambda name: bad)
    with pytest.raises(ValueError, match="not allowed"):
        rca.orchestrator_llm()
