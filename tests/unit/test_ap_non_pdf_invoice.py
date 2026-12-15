"""A bill sent as a Word file is labelled a possible invoice (2026-12-13).

A real O&M invoice arrived as ``INV#<number> <site>.docx`` under the subject
"<vendor> Invoice". Step 1 only parses PDFs, so it became a generic
``non_pdf_attachment`` review row, indistinguishable from the queue's noise,
and was dismissed with it. Step 1 now classifies a non-PDF attachment whose
filename, Office text or email subject says invoice as ``non_pdf_invoice``;
the Review Queue sorts those first, badges them, and keeps them out of a bulk
"dismiss all". Synthetic names only.
"""
from __future__ import annotations

import importlib.util
import io
import re
import sys
import zipfile
from pathlib import Path

import pytest

from tests.unit.test_ap_step1_commit_order import (
    Att, FakeConn, FakeProvider, FakeStore, _run,
)

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
DASH = ROOT / "dashboard" / "templates" / "dashboard.html"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.fixture(scope="module")
def step1():
    spec = importlib.util.spec_from_file_location("ap_step1_nonpdf", AP / "step1_fetch.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ap_step1_nonpdf"] = mod
    spec.loader.exec_module(mod)
    return mod


def _docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml",
                   f'<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def _xlsx(cells: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml",
                   "<sst>" + "".join(f"<si><t>{c}</t></si>" for c in cells) + "</sst>")
    return buf.getvalue()


class SubjectProvider(FakeProvider):
    """FakeProvider whose message subject the test chooses."""

    def __init__(self, events, mails, subject):
        super().__init__(events, mails=mails)
        self._subject = subject

    def get_message(self, mid):
        m = super().get_message(mid)
        m.subject = self._subject
        return m


# ── the signal ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fname, subject, raw, expect", [
    # the incident shape: invoice number in the filename
    ("INV#4410 PINEHOLLOW.docx", "Fairhaven Electric Invoice", b"", "filename"),
    ("inv-20931.xlsx", "", b"", "filename"),
    ("Invoice_Oct.jpg", "", b"", "filename"),
    # a generic filename whose document says so
    ("Document1.docx", "", _docx("INVOICE No. 77 Amount due $1,200"), "document text"),
    ("Book1.xlsx", "", _xlsx(["Invoice", "Total", "900"]), "document text"),
    # a photo of a bill under an invoice subject
    ("IMG_2231.jpg", "Re: Invoice 1182 for October", b"", "email subject"),
])
def test_possible_invoice_signals(step1, fname, subject, raw, expect):
    got = step1.non_pdf_invoice_signal(fname, subject, raw)
    assert got and expect in got


@pytest.mark.parametrize("fname, subject, raw", [
    # clipboard / signature images ride on any reply; the subject is not about them
    ("image001.png", "Re: Invoice 1182 for October", b""),
    ("image.png", "Fwd: invoice", b""),
    ("1700000000000blob.jpg", "Invoice question", b""),
    ("Outlook-abc12.png", "Invoice", b""),
    # nothing says bill anywhere
    ("Certificate Request.xlsx", "Insurance certificates", _xlsx(["Policy", "Insured"])),
    ("site-photo.jpg", "Panel washing done", b""),
    # words that merely start like "inv"
    ("inventory-2026.xlsx", "Spare parts", b""),
    ("investor-update.docx", "Q3 update", _docx("Quarterly investor letter")),
])
def test_noise_is_not_a_possible_invoice(step1, fname, subject, raw):
    assert step1.non_pdf_invoice_signal(fname, subject, raw) is None


def test_unreadable_office_file_is_not_an_error(step1):
    assert step1._office_text(b"PK not really a zip") == ""
    assert step1.non_pdf_invoice_signal("Document1.docx", "", b"\x00garbage") is None


# ── the row step 1 writes ─────────────────────────────────────────────────────

def test_word_invoice_becomes_a_possible_invoice_row(step1, monkeypatch):
    events: list = []
    prov = SubjectProvider(events, {"m1": [Att("INV#4410 PINEHOLLOW.docx", _docx("Services"), DOCX)]},
                           subject="Fairhaven Electric Invoice")
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn, store=FakeStore())
    [row] = [r[3] for r in conn.committed_invoices]
    assert row[8] == "review" and row[9] == "non_pdf_invoice"
    assert row[10].startswith("Possible invoice, not a PDF")
    assert "filename" in row[10]
    log = [r for r in conn.committed_scan if r[1] == "m1"][0]
    assert "(1 possible invoice(s))" in log[3]


def test_non_invoice_attachment_keeps_the_generic_label(step1, monkeypatch):
    events: list = []
    prov = SubjectProvider(events, {"m1": [Att("site-photo.jpg", b"\xff\xd8" + b"x" * 80_000, "image/jpeg")]},
                           subject="Panel washing done")
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn, store=FakeStore())
    [row] = [r[3] for r in conn.committed_invoices]
    assert row[9] == "non_pdf_attachment"
    log = [r for r in conn.committed_scan if r[1] == "m1"][0]
    assert "possible invoice" not in log[3]


# ── the Review Queue ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def page():
    return DASH.read_text()


def test_queue_names_and_sorts_possible_invoices_first(page):
    assert "non_pdf_invoice: 'Possible invoice" in page
    assert re.search(r"AP_REVIEW_FIRST\s*=\s*new Set\(\['non_pdf_invoice'\]\)", page)
    assert ".sort((a, b) => _apReviewRank(a) - _apReviewRank(b))" in page
    rank = re.search(r"const _apReviewRank = it => (.*?);\n", page, re.S).group(1)
    assert "AP_REVIEW_FIRST.has(it.classification) ? 0" in rank


def test_bulk_dismiss_all_leaves_possible_invoices_out(page):
    body = re.search(r"function _apReviewTargets\(shown, action\) \{(.*?)\n\}", page, re.S).group(1)
    assert "action === 'dismiss'" in body
    assert "!AP_REVIEW_FIRST.has(it.classification)" in body
    # a tick still wins: ticked rows are returned before the dismiss filter
    assert body.index("if (ticked.length)") < body.index("action === 'dismiss'")
