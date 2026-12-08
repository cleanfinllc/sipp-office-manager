"""Structural scan: the agent cannot send mail or move status itself.

Three rules, checked on the AST (not on a grep of comments):

1. nothing under ``core/om_agent/``, ``core/om_case/`` or the new script calls
   ``send_message`` / ``.send(`` on anything, directly or through ``getattr``;
2. nothing there writes ``UPDATE incident_tracker SET status``;
3. only ``executor.py`` imports ``transition`` or ``create_draft_once``.

The file list is DERIVED by globbing, so a new module is covered automatically.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT_DIR = ROOT / "core" / "om_agent"
CASE_DIR = ROOT / "core" / "om_case"
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "8-case-agent.py"

_FORBIDDEN_CALLS = {"send_message", "send", "sendmail", "post_send"}


def _files() -> list[Path]:
    files = sorted(AGENT_DIR.glob("*.py")) + sorted(CASE_DIR.glob("*.py"))
    assert files, "the agent package was not found where this test expects it"
    if SCRIPT.exists():
        files.append(SCRIPT)
    return files


def find_send_calls(source: str) -> list[str]:
    """Direct ``.send_message()`` / ``.send()`` calls, AND the indirect routes.

    The scan used to look only for a direct attribute call, so
    ``getattr(provider, "send_" + "message")`` passed. Any ``getattr`` whose
    attribute name is not a plain literal, or whose literal mentions ``send``,
    is flagged, as are ``eval`` / ``exec`` / ``__import__``: the agent has no
    legitimate need for dynamic attribute access, and the executor is the only
    writer.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _FORBIDDEN_CALLS:
            found.append(f"line {node.lineno}: .{func.attr}()")
        elif isinstance(func, ast.Name):
            if func.id in ("eval", "exec", "__import__"):
                found.append(f"line {node.lineno}: {func.id}()")
            if func.id in ("getattr", "setattr", "hasattr") and len(node.args) >= 2:
                name = node.args[1]
                if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                    found.append(f"line {node.lineno}: {func.id}() with a computed name")
                elif "send" in name.value.lower():
                    found.append(f"line {node.lineno}: {func.id}(..., {name.value!r})")
    return found


def test_no_send_calls_anywhere_in_the_agent():
    offenders = []
    for path in _files():
        offenders += [f"{path.name} {hit}"
                      for hit in find_send_calls(path.read_text(encoding="utf-8"))]
    assert not offenders, (
        "the agent must never send mail — vendor messages are drafts a human "
        f"sends. Offending calls: {offenders}")


_RAW_STATUS = re.compile(r"UPDATE\s+incident_tracker\b[^;]*?\bstatus\s*=", re.I | re.S)


def find_raw_status_updates(source: str) -> list[str]:
    """``UPDATE incident_tracker ... status =`` however the SQL is assembled.

    The string pieces of each function are gathered in source order and
    searched as one text, so ``"UPDATE incident_tracker " + "SET status = ?"``,
    adjacent literals on two lines and ``sql += "SET status ..."`` are all
    seen. (The repo-wide ratchet greps raw source lines and misses the
    two-line style that SQL is normally written in.)
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        pieces = sorted(
            ((n.lineno, n.col_offset, n.value) for n in ast.walk(node)
             if isinstance(n, ast.Constant) and isinstance(n.value, str)))
        blob = " ".join(text for _l, _c, text in pieces)
        if _RAW_STATUS.search(blob):
            found.append(f"function {node.name} (line {node.lineno})")
    return found


def test_no_raw_status_update_outside_transition():
    offenders = []
    for path in _files():
        offenders += [f"{path.name} {hit}" for hit in
                      find_raw_status_updates(path.read_text(encoding="utf-8"))]
    assert not offenders, (
        "status moves only through core.incident_state.transition — "
        f"raw UPDATEs found in {offenders}")


# ── The detectors themselves: the mutations that used to stay green ──────────

def test_the_send_detector_sees_indirect_routes():
    assert find_send_calls('provider.send_message(to="x")')
    assert find_send_calls('getattr(provider, "send_" + "message")(to="x")')
    assert find_send_calls('getattr(provider, "send_message")')
    assert find_send_calls('getattr(provider, name)')
    assert find_send_calls('eval("provider.send_message()")')
    assert not find_send_calls('getattr(row, "status")')
    assert not find_send_calls('provider.create_draft(to="x")')


def test_the_status_detector_sees_split_sql():
    one_line = 'def f(c):\n    c.execute("UPDATE incident_tracker SET status = ?")'
    plus = ('def f(c):\n    c.execute("UPDATE incident_tracker " + '
            '"SET status = \'CLOSED\'")')
    two_lines = ('def f(c):\n    c.execute(\n        "UPDATE incident_tracker "\n'
                 '        "SET status = \'CLOSED\' WHERE incident_id = ?")')
    augmented = ('def f(c):\n    sql = "UPDATE incident_tracker "\n'
                 '    sql += "SET status = ?"\n    c.execute(sql)')
    for src in (one_line, plus, two_lines, augmented):
        assert find_raw_status_updates(src), src
    notes = 'def f(c):\n    c.execute("UPDATE incident_tracker SET notes = ?")'
    other = 'def f(c):\n    c.execute("UPDATE agent_runs SET status = ?")'
    assert not find_raw_status_updates(notes)
    assert not find_raw_status_updates(other)


def test_only_the_executor_imports_the_write_paths():
    offenders = []
    for path in _files():
        if path.name == "executor.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                if node.module == "core.incident_state" and "transition" in names:
                    offenders.append(f"{path.name} imports transition")
                if node.module == "core.db_items" and "create_draft_once" in names:
                    offenders.append(f"{path.name} imports create_draft_once")
    assert not offenders, (
        "only core/om_agent/executor.py may import the write paths — "
        f"found: {offenders}")


def test_the_executor_itself_does_import_them():
    """Guard against the scan passing because the rule moved out of everyone."""
    tree = ast.parse((AGENT_DIR / "executor.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in (
                "core.incident_state", "core.db_items"):
            imported |= {alias.name for alias in node.names}
    assert {"transition", "create_draft_once"} <= imported
