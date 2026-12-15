"""No AP record may be reachable from nowhere.

`/api/ap/invoices?status=open` excludes `status='review'`, and the review queue
used to exclude `classification IN ('payment_notice','credit_memo')` as "AR, not
AP". Together those two filters produced rows that existed in the database with
their PDF in Drive and appeared on NO screen and under NO button.

Found live on 2026-09-01: invoice #203 ("Invoice 40647 from Northwind Accounting") had
been invisible since 2026-08-17, and every PPA invoice the AP mailbox receives
falls into the same hole — three more landed the same morning.

"Not my queue" is a reason to sort something to the bottom. It is never a reason
to make it unreachable, because the only exit from `review` is a human pressing
Promote or Dismiss on a screen that shows it.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AP_PY = ROOT / "dashboard" / "blueprints" / "ap.py"
TEMPLATE = ROOT / "dashboard" / "templates" / "dashboard.html"


@pytest.fixture(scope="module")
def review_queue_sql() -> str:
    """The SQL string literals inside api_ap_review_queue, via AST."""
    tree = ast.parse(AP_PY.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "api_ap_review_queue":
            # The DOCSTRING is excluded deliberately: it names the very filter
            # this file forbids, in prose explaining why it was removed. Scan
            # the executable strings only, or the comment fails its own test.
            doc = ast.get_docstring(node, clean=False)
            return " ".join(
                " ".join(str(c.value).split())
                for c in ast.walk(node)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)
                and c.value != doc
            )
    pytest.fail("api_ap_review_queue not found — did the route move?")


def test_the_fixture_actually_found_the_query(review_queue_sql):
    """Guards every assertion below from passing vacuously on an empty string."""
    assert "FROM invoices" in review_queue_sql
    assert "status = 'review'" in review_queue_sql


def test_review_queue_does_not_filter_on_classification(review_queue_sql):
    """The exact filter that made payment_notice rows unreachable."""
    assert "payment_notice" not in review_queue_sql, (
        "the review queue must not exclude payment_notice — the Open list "
        "already excludes status='review', so filtering here too leaves the row "
        "on no screen at all"
    )
    assert "credit_memo" not in review_queue_sql
    assert "classification NOT IN" not in review_queue_sql


def test_review_queue_still_returns_the_classification(review_queue_sql):
    """Sorting and badging AR items depends on the column coming back."""
    assert "classification" in review_queue_sql, (
        "the UI de-emphasises AR rows instead of hiding them, which needs the "
        "classification in the payload"
    )


def test_open_list_still_excludes_review(review_queue_sql):
    """The other half of the pair, asserted so the hole cannot reopen from
    the opposite side: if Open ever stops excluding review, this file's
    reasoning changes and someone should re-read it."""
    src = AP_PY.read_text()
    import sys
    sys.path.insert(0, str(AP_PY.parents[2] / "modules" / "ap-checker" / "scripts"))
    import _common
    # The Open list is now built from OPEN_STATUSES (D6); it excludes review
    # because review is not a member.
    assert "WHERE status IN {sql_in(OPEN_STATUSES)}" in src
    assert "review" not in _common.OPEN_STATUSES, (
        "the Open list is expected to exclude review; if that changed, revisit "
        "whether the review queue is still the only surface for these rows"
    )


class TestFrontEnd:
    @pytest.fixture(scope="class")
    def renderer(self) -> str:
        """The loader and the renderer: loading and drawing were split when the
        queue gained kind/text filters and the bulk bar (2026-12-11)."""
        src = TEMPLATE.read_text()
        parts = []
        for name in ("async function loadApReviewQueue()",
                     "function renderApReviewQueue()"):
            m = re.search(re.escape(name) + r"[\s\S]*?\n\}\n", src)
            assert m, f"{name} not found in the template"
            parts.append(m.group(0))
        return "\n".join(parts)

    def test_ar_rows_are_sorted_not_filtered(self, renderer):
        assert ".sort(" in renderer, "AR rows are ordered last, not removed"
        assert ".filter(it => !isAr" not in renderer.replace(" ", "")

    def test_ar_rows_keep_their_action_buttons(self, renderer):
        """Visible but un-actionable would be the same bug wearing a hat."""
        assert "reviewReclassify(${item.id},'promote'" in renderer
        assert "reviewReclassify(${item.id},'dismiss'" in renderer

    def test_ar_rows_are_marked(self, renderer):
        assert "AR" in renderer and "arCount" in renderer

    def test_no_kind_is_preselected(self):
        """The kind filter starts on All; a default that hid AR rows would be
        the original hole reached by a different route."""
        src = TEMPLATE.read_text()
        assert "let _apReviewKind = '';" in src

    def test_bulk_bar_acts_only_on_rows_the_filters_show(self):
        """A bulk dismiss must never touch a row the operator cannot see."""
        src = TEMPLATE.read_text()
        m = re.search(r"async function reviewBulk\(action\)[\s\S]*?\n\}\n", src)
        assert m, "reviewBulk not found"
        assert "_apReviewTargets(_apReviewVisible(), action)" in m.group(0)
