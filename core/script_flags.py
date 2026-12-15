"""Derive a script's accepted command-line flags from its own source.

One definition, shared by ``BaseAgent.forward_known_flags`` (what a wrapper may
forward), ``office_manager._script_boolean_flags`` and the parity tests. The
flags are read from the script's ``add_argument`` calls with ``ast`` — never
hand-typed and never regex-scanned, so a wrapper cannot drift from the argparse
block it feeds (CLAUDE.md, "An agent wrapper's flag whitelist can silently
drop a flag").
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_BOOL_ACTIONS = ("store_true", "store_false")


@dataclass(frozen=True)
class ScriptFlag:
    opts: tuple          # ("--no-email",) ; empty for a positional
    dest: str            # argparse dest (explicit ``dest=`` or derived)
    action: str | None   # "store_true", "store_false", "append", ... or None
    type_name: str | None  # "int", "float", ... (Name only) or None
    positional: bool = False
    nargs: str | None = None   # "+", "*", "?" or an int rendered as str
    group: str | None = None   # mutually-exclusive group id within the script

    @property
    def is_bool(self) -> bool:
        return self.action in _BOOL_ACTIONS

    @property
    def primary(self) -> str:
        """The spelling to emit: the first long option."""
        return self.opts[0] if self.opts else self.dest


def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


@lru_cache(maxsize=None)
def _parse(path_str: str):
    try:
        tree = ast.parse(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return (), False, False
    flags: list[ScriptFlag] = []
    known_args = False
    # ``g = parser.add_mutually_exclusive_group()`` -> group id by variable name
    groups: dict = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "add_mutually_exclusive_group"):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    groups[t.id] = f"{t.id}@{node.lineno}"
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "parse_known_args":
            known_args = True
            continue
        if node.func.attr != "add_argument":
            continue
        strs = [s for s in (_const_str(a) for a in node.args) if s]
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        action = _const_str(kw["action"]) if "action" in kw else None
        type_name = kw["type"].id if isinstance(kw.get("type"), ast.Name) else None
        dest = _const_str(kw["dest"]) if "dest" in kw else None
        nargs = None
        if isinstance(kw.get("nargs"), ast.Constant):
            nargs = str(kw["nargs"].value)
        owner = node.func.value
        group = groups.get(owner.id) if isinstance(owner, ast.Name) else None
        opts = tuple(s for s in strs if s.startswith("-"))
        longs = tuple(s for s in opts if s.startswith("--"))
        ordered = longs + tuple(s for s in opts if not s.startswith("--"))
        if not opts:
            if strs:
                flags.append(ScriptFlag((), dest or strs[0], action, type_name, True, nargs, group))
            continue
        if dest is None:
            dest = (longs[0] if longs else opts[0]).lstrip("-").replace("-", "_")
        flags.append(ScriptFlag(ordered, dest, action, type_name, False, nargs, group))
    return tuple(flags), known_args, True


def script_flags(script_path) -> tuple:
    """Every ``add_argument`` in the script, as ``ScriptFlag`` records."""
    return _parse(str(script_path))[0]


def accepts_unknown(script_path) -> bool:
    """True when the script parses with ``parse_known_args`` (unknown flags are
    tolerated, so forwarding one cannot exit 2)."""
    return _parse(str(script_path))[1]


def script_readable(script_path) -> bool:
    """False when the script is missing or does not parse — its flags are then
    unknown, not empty."""
    return _parse(str(script_path))[2]


def long_options(script_path) -> frozenset:
    return frozenset(o for f in script_flags(script_path) for o in f.opts)


def boolean_options(script_path) -> frozenset:
    return frozenset(o for f in script_flags(script_path) if f.is_bool for o in f.opts)


def norm(key: str) -> str:
    """``--no-email`` / ``no_email`` / ``--no_email`` -> ``no-email``."""
    return str(key).lstrip("-").replace("_", "-").lower()
