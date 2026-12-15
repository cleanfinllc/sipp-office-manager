"""Negative tests for dashboard `_flags_to_cli_args` value validation.

`/api/execute/<agent>` turns request-body flag values into argv elements for a
local process. The command is built with list argv and no shell, so a value like
`; rm -rf /` is inert even if it slipped through — but it must not slip through:
these assert that shell metacharacters, option-injection, and path traversal all
raise ValueError (→ HTTP 400) rather than reaching the argv list.
"""
from __future__ import annotations

import pytest

from dashboard.app import AGENT_RUN_CONFIGS, _flags_to_cli_args


def _first_flag(flag_type: str):
    """Return (agent_key, flag_name) for the first flag of the given type."""
    for agent_key in sorted(AGENT_RUN_CONFIGS):
        for flag in AGENT_RUN_CONFIGS[agent_key]["flags"]:
            if flag["type"] == flag_type:
                return agent_key, flag["name"]
    return None, None


STR_AGENT, STR_FLAG = _first_flag("str")
INT_AGENT, INT_FLAG = _first_flag("int")


@pytest.mark.skipif(STR_FLAG is None, reason="no str flag in any agent config")
@pytest.mark.parametrize("bad", [
    "; rm -rf /",
    "$(reboot)",
    "`id`",
    "a | b",
    "a && b",
    "x=y",
    "line\nbreak",
    'quote"inject',
])
def test_str_flag_rejects_shell_metacharacters(bad):
    with pytest.raises(ValueError):
        _flags_to_cli_args(STR_AGENT, {STR_FLAG: bad})


@pytest.mark.skipif(STR_FLAG is None, reason="no str flag in any agent config")
@pytest.mark.parametrize("bad", [
    "../../etc/passwd",
    "a/../../b",
    "/etc/shadow",
    "/absolute/path",
])
def test_str_flag_rejects_path_traversal_and_absolute(bad):
    with pytest.raises(ValueError):
        _flags_to_cli_args(STR_AGENT, {STR_FLAG: bad})


@pytest.mark.skipif(STR_FLAG is None, reason="no str flag in any agent config")
def test_str_flag_accepts_a_plain_relative_value():
    # A benign relative name must still work (regression guard for the tightening).
    args = _flags_to_cli_args(STR_AGENT, {STR_FLAG: "Staging"})
    assert "Staging" in args


@pytest.mark.skipif(INT_FLAG is None, reason="no int flag in any agent config")
@pytest.mark.parametrize("bad", ["--extra-arg", "3; drop", "abc", "-1", "1.5"])
def test_int_flag_rejects_non_digits(bad):
    with pytest.raises(ValueError):
        _flags_to_cli_args(INT_AGENT, {INT_FLAG: bad})
