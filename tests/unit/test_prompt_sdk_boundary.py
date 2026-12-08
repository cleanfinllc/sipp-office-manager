"""Third-party SDKs receive EXACT ``str`` objects, never a ``RenderedPrompt``.

Measured live on 2026-11-13, the day prompts moved to config: google-genai
silently DROPPED a ``RenderedPrompt`` system instruction (12 prompt tokens fell
to 4 — the model never saw its instructions) and answered ``400 Request has
empty input`` for a ``RenderedPrompt`` user turn, while the case agent still
reported ``ok`` with no proposals. The first unit test of this path used a
fake client that accepts anything, so it passed. These assert the exact TYPE
the SDK is handed — ``type(x) is str`` — which is what a fake can check.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace

from core.prompts import RenderedPrompt, plain


def _exact_str(value) -> bool:
    if isinstance(value, str):
        return type(value) is str
    if isinstance(value, (list, tuple)):
        return all(_exact_str(v) for v in value)
    if isinstance(value, dict):
        return all(_exact_str(v) for v in value.values())
    return True


def test_plain_strips_the_subclass_everywhere_and_keeps_the_text():
    rp = RenderedPrompt("rules", "x")
    out = plain({"a": [rp, ("b", rp)], "c": rp, "n": 3})
    assert _exact_str(out) and out["c"] == "rules" and out["n"] == 3
    assert type(plain(rp)) is str and plain("s") == "s"


def test_the_gemini_backend_hands_the_sdk_exact_strings_and_still_traces():
    from core.llm_client import _GeminiBackend

    seen = {}
    backend = _GeminiBackend.__new__(_GeminiBackend)
    backend.model, backend.thinking_level, backend.task = "gemini-3.5-flash-lite", "", "t"
    backend.last_usage = {}
    backend._cfg = lambda **kw: kw

    def generate_content(*, model, config, contents):
        seen["config"], seen["contents"] = config, contents
        usage = SimpleNamespace(prompt_token_count=1, candidates_token_count=1,
                                thoughts_token_count=0)
        return SimpleNamespace(usage_metadata=usage, text="{}")

    backend._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    system, user = RenderedPrompt("rules", "sys_id"), RenderedPrompt("case", "user_id")
    backend._generate_content(user, system_instruction=system)
    assert type(seen["contents"]) is str and seen["contents"] == "case"
    assert type(seen["config"]["system_instruction"]) is str
    assert backend.last_usage["prompt_id"] == "sys_id+user_id"

    backend._generate_content([user, "x"], system_instruction=system)
    assert _exact_str(seen["contents"])


def test_every_litellm_call_hands_exact_strings(monkeypatch):
    from core import llm_client

    calls = []

    def completion(**kw):
        calls.append(kw)
        msg = SimpleNamespace(content='{"intent": "x"}')
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=completion))
    backend = llm_client._LiteLLMBackend.__new__(llm_client._LiteLLMBackend)
    backend.model = "openai/x"
    system, user = RenderedPrompt("rules", "s"), RenderedPrompt("q", "u")
    backend.generate_text(system, user)
    backend._generate(system, user)
    backend.generate_json_with_images(system, user, ["aGk="])
    assert len(calls) == 3
    for kw in calls:
        assert _exact_str(kw["messages"]), kw["messages"]


def test_the_ae_agent_gets_an_exact_string_prompt():
    import ast
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "core" / "ae_analyst.py").read_text()
    calls = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
             and getattr(n.func, "id", "") == "create_react_agent"]
    assert calls
    for call in calls:
        prompt = next(kw.value for kw in call.keywords if kw.arg == "prompt")
        assert isinstance(prompt, ast.Call) and ast.unparse(prompt.func) == "str.__str__", (
            "langchain must be handed str.__str__(prompt), not a RenderedPrompt")
