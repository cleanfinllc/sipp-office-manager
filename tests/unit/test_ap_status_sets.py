"""AP status sets are defined once (WS8 item 7, decision D6).

The daily summary's "Open AP" used `status NOT IN ('filed')`, so after the
2026-11-09 backfill it counted paid and deleted rows. Every hand-typed list had
drifted from its neighbours; the lists now come from `_common`, and this file
fails if a SQL string in the AP module or `dashboard/blueprints/ap.py` spells
one by hand again.
"""
from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AP))

import _common  # noqa: E402

ALL_STATUSES = {"fetched", "parsed", "pending_approval", "approved", "error", "review",
                "filed", "paid", "dismissed", "deleted", "unrouted"}

SCANNED = sorted(AP.glob("*.py")) + [ROOT / "dashboard" / "blueprints" / "ap.py"]

_HAND_LIST = re.compile(r"\bstatus\b\s*(?:NOT\s+)?IN\s*\(\s*['\"]|\bstatus\b\s*!=\s*'", re.IGNORECASE)
_LOOKS_LIKE_SQL = re.compile(r"\b(SELECT|UPDATE|INSERT|DELETE)\b|\bWHERE\b", re.IGNORECASE)


def _sql_strings(path: Path):
    tree = ast.parse(path.read_text())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                docstrings.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            if _LOOKS_LIKE_SQL.search(node.value):
                yield node.lineno, node.value


def test_the_sets_partition_every_status():
    parts = [set(_common.OPEN_STATUSES), {_common.REVIEW_STATUS}, set(_common.TERMINAL_STATUSES)]
    assert set().union(*parts) == ALL_STATUSES
    assert sum(len(p) for p in parts) == len(ALL_STATUSES), "the three sets must not overlap"
    assert set(_common.ACTIVE_STATUSES) == set(_common.OPEN_STATUSES) | {"review"}


def test_paid_and_deleted_are_never_open():
    assert not {"paid", "deleted", "filed", "dismissed", "unrouted", "review"} & set(_common.OPEN_STATUSES)


def test_sql_in_renders_a_valid_list():
    assert _common.sql_in(("a", "b")) == "('a', 'b')"
    assert _common.sql_in(("o'x",)) == "('o''x')"


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: p.name)
def test_no_sql_spells_a_status_list_by_hand(path):
    offenders = [(line, " ".join(sql.split())[:90]) for line, sql in _sql_strings(path)
                 if _HAND_LIST.search(sql)]
    assert not offenders, (
        f"{path.name} spells a status list in SQL by hand; use "
        f"sql_in(OPEN_STATUSES / ACTIVE_STATUSES / ...) from _common: {offenders}")


def test_the_scan_would_catch_the_old_defect():
    """Guard the guard: the exact string the summary used must trip the regex."""
    assert _HAND_LIST.search("SELECT 1 FROM invoices WHERE status NOT IN ('filed')")
    assert _HAND_LIST.search("... AND status IN ('fetched','review','error')")
    assert _HAND_LIST.search("... WHERE id=? AND status != 'filed'")
    assert not _HAND_LIST.search("WHERE status IN {sql_in(OPEN_STATUSES)}")


# ── the daily summary now counts what the dashboard's Open list shows ────────

@pytest.fixture(scope="module")
def runner():
    spec = importlib.util.spec_from_file_location("ap_run_checker_sets", AP / "run-ap-checker.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ap_run_checker_sets"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _SummaryConn:
    """A table with every status in it; honours the status list in the SQL."""

    ROWS = [{"vendor_name": f"V-{s}", "invoice_number": s, "amount_due": 10.0, "currency": "USD",
             "due_date": "2026-12-01", "billed_to_llc": None, "status": s, "inbox_path": None,
             "filed_path": None, "fetched_at": None} for s in sorted(ALL_STATUSES)]

    def execute(self, sql, params=None):
        m = re.search(r"status IN \(([^)]*)\)", sql)
        keep = set(re.findall(r"'([^']+)'", m.group(1))) if m else ALL_STATUSES
        return _Cur([r for r in self.ROWS if r["status"] in keep])


def test_open_ap_table_excludes_paid_deleted_filed_dismissed_review_unrouted(runner):
    html = runner._aging_html(_SummaryConn())
    for status in ("fetched", "parsed", "pending_approval", "approved", "error"):
        assert f"V-{status}" in html, status
    for status in ("filed", "paid", "deleted", "dismissed", "review", "unrouted"):
        assert f"V-{status}</td>" not in html, f"{status} must not be counted as open AP"
