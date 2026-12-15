"""The O&M case agent — proposes, policy disposes.

Public surface: :func:`run_case`, :func:`run_open_cases`, the action vocabulary,
the policy gate, and the executor. Nothing here sends mail or closes a ticket.
"""
from .actions import ACTIONS, ActionError, ProposedAction, clamp_mode, validate_args
from .executor import approve_and_execute, decide_and_execute
from .graph import CaseRunResult, build_graph, config, run_case, run_open_cases
from .policy import Decision, evaluate
from .prompt import PROMPT_VERSION, SYSTEM_PROMPT, prompt_hash

__all__ = [
    "ACTIONS",
    "ActionError",
    "ProposedAction",
    "clamp_mode",
    "validate_args",
    "approve_and_execute",
    "decide_and_execute",
    "CaseRunResult",
    "build_graph",
    "config",
    "run_case",
    "run_open_cases",
    "Decision",
    "evaluate",
    "PROMPT_VERSION",
    "SYSTEM_PROMPT",
    "prompt_hash",
]
