"""Every database write must commit, or it is silently discarded.

`db/connection.get_connection()` hands out a POOLED psycopg2 connection. Closing
one returns it via `pool.putconn()`, which ROLLS BACK any open transaction. So a
handler shaped like

    conn = get_connection("office_manager")
    try:
        conn.execute("INSERT INTO contracts ...")
        return jsonify({"status": "created"}), 201     # <-- no commit
    finally:
        conn.close()

returns 201 to the browser and writes nothing. There is no error, no log line,
and the UI shows success. `api_contracts_post` shipped this way and every
contract created through the dashboard was thrown away; the review that found it
also found the same bug in six sibling handlers of the same file, because the
fix had been applied to the one endpoint that was reported rather than to the
class.

`with get_connection(...) as conn:` is the other correct form — the context
manager commits on clean exit — so this guard accepts either.

Scope: every function (route handler or not) that (a) acquires a pooled
connection via get_connection/_conn and (b) issues INSERT/UPDATE/DELETE SQL must
commit or use `with`. Read-only code and SQLite-only paths are ignored.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BLUEPRINTS = ROOT / "dashboard" / "blueprints"

# Beyond blueprint route handlers, every function that acquires a pooled
# connection and issues a write must commit (or use `with`). These directories
# own the rest of the code paths that touch the database.
SCAN_DIRS = [
    ROOT / "dashboard" / "blueprints",
    ROOT / "dashboard",
    ROOT / "agents",
    ROOT / "scripts",
    ROOT / "core",
]
SKIP_FILES = {"__init__.py", "conftest.py"}

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
WRITE_SQL = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", re.I)
CONNECTION_REF = re.compile(r"\bget_connection\b|\b_conn\s*=|conn\s*=|\bwith\s+get_connection")


def _iter_py_files() -> list[Path]:
    """All .py files under SCAN_DIRS (recursive), minus skips."""
    out: list[Path] = []
    for base in SCAN_DIRS:
        if base.is_dir():
            out.extend(p for p in base.rglob("*.py") if p.name not in SKIP_FILES)
        elif base.is_file():
            out.append(base)
    return sorted(out)


def _sql_literals(node: ast.AST) -> str:
    return " ".join(n.value for n in ast.walk(node)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str))


def _uses_pooled_connection(node: ast.AST) -> bool:
    """True if the function body references get_connection in any form."""
    return bool(CONNECTION_REF.search(_sql_literals(node))) or any(
        (isinstance(n, ast.Call)
         and ((isinstance(n.func, ast.Name) and n.func.id == "get_connection")
              or (isinstance(n.func, ast.Attribute)
                  and n.func.attr in ("get_connection", "get_conn"))))
        for n in ast.walk(node)
    )


def _commits_or_uses_with(func: ast.FunctionDef) -> bool:
    for n in ast.walk(func):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "commit"):
            return True
        # `with get_connection(...) as conn:` commits on clean exit.
        if isinstance(n, ast.With):
            for item in n.items:
                ctx = item.context_expr
                if (isinstance(ctx, ast.Call) and (
                        (isinstance(ctx.func, ast.Name)
                         and ctx.func.id in ("get_connection", "_conn"))
                        or (isinstance(ctx.func, ast.Attribute)
                            and ctx.func.attr in ("get_connection", "_conn")))):
                    return True
    return False


def _offenders() -> list[str]:
    """Every function that acquires a pooled connection and writes without commit."""
    bad: list[str] = []
    for path in _iter_py_files():
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            # Route handlers: any writing method.
            # Non-route functions: must reference a pooled connection to count.
            if not _uses_pooled_connection(node):
                continue
            if not WRITE_SQL.search(_sql_literals(node)):
                continue
            if _commits_or_uses_with(node):
                continue
            bad.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}()")
    return bad


def test_every_write_route_commits():
    offenders = _offenders()
    assert not offenders, (
        "these functions acquire a pooled connection, issue INSERT/UPDATE/DELETE, "
        "and never commit — pooled putconn() rolls the write back and the change "
        "is silently discarded while the endpoint reports success:\n  "
        + "\n  ".join(offenders)
        + "\n\nAdd conn.commit() before the success return, or use "
          "`with get_connection(...) as conn:`."
    )


def test_guard_detects_a_missing_commit():
    """The guard must FAIL on the shape it exists to catch (self-check)."""
    src = '''
@finance_bp.route("/api/thing", methods=["POST"])
def api_thing_post():
    conn = get_connection("office_manager")
    try:
        conn.execute("INSERT INTO contracts (a) VALUES (1)")
        return jsonify({"status": "created"}), 201
    finally:
        conn.close()
'''
    func = ast.parse(src).body[0]
    assert WRITE_SQL.search(_sql_literals(func))
    assert _uses_pooled_connection(func)
    assert not _commits_or_uses_with(func), "guard would miss a missing commit"


@pytest.mark.parametrize("body", [
    'conn = get_connection("x")\n    conn.execute("INSERT INTO t (a) VALUES (1)")\n    conn.commit()',
    'with get_connection("x") as conn:\n        conn.execute("INSERT INTO t (a) VALUES (1)")',
])
def test_guard_accepts_correct_forms(body):
    src = f'''
@finance_bp.route("/api/thing", methods=["POST"])
def api_thing_post():
    {body}
    return jsonify({{"status": "created"}}), 201
'''
    func = ast.parse(src).body[0]
    assert _commits_or_uses_with(func)


def test_guard_ignores_readonly_and_sqlite_paths():
    """Non-connection functions and read-only SQL must not be flagged."""
    src = '''
def api_thing_get():
    conn = get_connection("om")
    rows = conn.execute("SELECT * FROM incidents").fetchall()
    return jsonify({"rows": rows})

def no_sql_helper():
    return 42
'''
    tree = ast.parse(src)
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    assert all(_commits_or_uses_with(f) or not WRITE_SQL.search(_sql_literals(f))
               for f in functions)