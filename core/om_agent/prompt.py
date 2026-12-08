"""The case agent's system prompt — tracked config, hash-pinned.

The text lives in ``config/prompts/om_case_agent.md`` (in git, reviewed like
code, no tenant data). It used to be a string here with a hand-bumped
``PROMPT_VERSION``; a change that forgot the bump was invisible. Now the
identity of the instructions IS their content hash: ``agent_runs.prompt_hash``
stores the hash of the exact text sent, and ``PROMPT_VERSION`` is derived
from it.

The prompt's rules are defence in depth. Every one that matters — no send,
status only through the policy's two events, money never autonomous,
recipients from the vendor record — is enforced in code by
``core/om_agent/policy.py`` and ``executor.py`` whatever the prompt says.
"""
from __future__ import annotations

from core.prompts import RenderedPrompt, render, sha256_text

PROMPT_ID = "om_case_agent"


def system_prompt() -> RenderedPrompt:
    return render(PROMPT_ID)


SYSTEM_PROMPT: RenderedPrompt = system_prompt()

PROMPT_VERSION = f"{PROMPT_ID}@{SYSTEM_PROMPT.short_hash}"


def prompt_hash(text: str | None = None) -> str:
    """Hash of the exact instructions sent (default: the tracked prompt)."""
    return sha256_text(SYSTEM_PROMPT if text is None else text)[:32]
