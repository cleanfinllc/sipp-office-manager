"""AP step 1 — commit, then acknowledge (WS8 items 1, 2, 3, 10).

The Gmail Completed label is what drops a message out of the intake queue, so it
must be applied only AFTER that message's invoice rows and scan-log row are
committed. These tests drive the real `fetch_invoices` against a fake provider,
connection and store and assert the CALL ORDER, which is the property that
matters: a test that only checked "a label was applied" passed on both sides of
the defect.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AP))


@pytest.fixture(scope="module")
def step1():
    spec = importlib.util.spec_from_file_location("ap_step1_commit_order", AP / "step1_fetch.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ap_step1_commit_order"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── fakes ────────────────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []


class FakeConn:
    """Records every statement and commit in ONE ordered event list."""

    def __init__(self, events, *, prior=None, hashes=None, fail_insert_for=None):
        self.events = events
        self.prior = prior or {}            # message_id -> latest scan result
        self.hashes = hashes or {}          # sha -> (id, status)
        self.fail_insert_for = fail_insert_for or set()
        self.invoice_rows = []              # (message_id, filename, status, classification, note)
        self.scan_rows = []                 # (message_id, result, notes)
        self._pending = []                  # rows written since the last commit
        self._marks = []                    # open SAVEPOINT positions
        self.committed_invoices = []
        self.committed_scan = []

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        head = flat.split(" ", 1)[0].upper()
        if head == "SAVEPOINT":
            self.events.append(head)
            self._marks.append(len(self._pending))
            return _Cur()
        if head == "RELEASE":
            self.events.append(head)
            self._marks.pop()
            return _Cur()
        if flat.upper().startswith("ROLLBACK TO"):
            self.events.append("ROLLBACK_TO")
            del self._pending[self._marks[-1]:]
            return _Cur()
        if "FROM ap_scan_log" in flat and flat.startswith("SELECT result"):
            r = self.prior.get(params[0])
            return _Cur({"result": r} if r else None)
        if "FROM invoices WHERE content_sha256" in flat:
            h = self.hashes.get(params[0])
            return _Cur({"id": h[0], "status": h[1]} if h else None)
        if "FROM invoices WHERE attachment_filename" in flat:
            return _Cur(None)
        if flat.startswith("INSERT INTO invoices"):
            mid, fname = params[0], params[5]
            if mid in self.fail_insert_for:
                raise RuntimeError("simulated DB failure")
            row = ("inv", mid, fname, params)
            self.events.append(("INSERT_INVOICE", mid))
            self._pending.append(row)
            return _Cur()
        if flat.startswith("INSERT INTO ap_scan_log"):
            mid, result, notes = params
            self.events.append(("SCAN_LOG", mid, result))
            self._pending.append(("log", mid, result, notes))
            return _Cur()
        return _Cur()

    def commit(self):
        self.events.append("COMMIT")
        for p in self._pending:
            (self.committed_invoices if p[0] == "inv" else self.committed_scan).append(p)
        self._pending = []

    def rollback(self):
        self._pending = []

    def close(self):
        self.events.append("CLOSE")


@dataclass
class Att:
    filename: str
    content: bytes
    content_type: str = "application/pdf"


@dataclass
class Msg:
    message_id: str


@dataclass
class Page:
    messages: list
    next_page_token: str | None = None


@dataclass
class FakeProvider:
    events: list
    mails: dict = field(default_factory=dict)       # id -> list[Att] | Exception
    label_fail: set = field(default_factory=set)
    dates: dict = field(default_factory=dict)

    def list_labels(self):
        return [{"id": "L1", "name": "Acme-invoice/Completed"}]

    def fetch_messages(self, **kw):
        return Page([Msg(i) for i in reversed(list(self.mails))])   # newest first

    def get_message(self, mid):
        class M:
            from_ = "Billing <ar@acme-solar.example>"
            subject = "Invoice"
            thread_id = "t-" + mid
            date = self.dates.get(mid, "2026-11-05T10:00:00+00:00")
        return M()

    def fetch_attachments(self, mid):
        v = self.mails[mid]
        if isinstance(v, Exception):
            raise v
        return v

    def modify_message_labels(self, mid, add_label_ids=None, remove_label_ids=None):
        if mid in self.label_fail:
            raise RuntimeError("label API down")
        self.events.append(("LABEL", mid))


class FakeStore:
    def __init__(self):
        self.files = {}

    def list_folders(self, p):
        return []

    def makedirs(self, p):
        pass

    def exists(self, p):
        return p in self.files

    def write_bytes(self, p, b):
        self.files[p] = b


CONFIG = {
    "gmail": {"source_label": "Acme-invoice", "completed_label": "Acme-invoice/Completed",
              "max_emails_per_run": 50},
    "paths": {"inbox_folder": "Invoices/Inbox"},
}


def _run(step1, monkeypatch, provider, conn, store=None, **kw):
    monkeypatch.setattr(step1, "init_db", lambda c=None: True)
    monkeypatch.setattr(step1, "open_db", lambda c=None: (conn, None, None))
    monkeypatch.setattr(step1, "save_db", lambda c, d=None, t=None: (c.commit(), c.close()))
    monkeypatch.setattr(step1, "get_gmail_provider", lambda c: provider)
    monkeypatch.setattr(step1, "classify_pdf",
                        lambda b, f, sender="", subject="", vendor_context=None:
                        ("invoice", "invoice", "test"))
    monkeypatch.setattr(step1, "identify_vendor_for_intake",
                        lambda *a, **k: ("Acme Solar", 0.9))
    monkeypatch.setattr(step1, "_extract_pdf_text", lambda b: "text")
    return step1.fetch_invoices(CONFIG, store=store or FakeStore(), **kw)


def _label_index(events, mid):
    return events.index(("LABEL", mid))


# ── item 1 ───────────────────────────────────────────────────────────────────

def test_rows_and_scan_log_are_committed_before_the_label(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("a.pdf", b"%PDF-1 a")]})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)

    ins = events.index(("INSERT_INVOICE", "m1"))
    log = events.index(("SCAN_LOG", "m1", "ok"))
    commit = next(i for i, e in enumerate(events) if e == "COMMIT" and i > log)
    label = _label_index(events, "m1")
    assert ins < log < commit < label, (
        "the label drops the message from the intake queue — it must come AFTER "
        f"the commit of the rows it stands for; got {events}")


def test_every_message_commits_before_its_own_label_not_one_commit_at_the_end(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={f"m{i}": [Att(f"{i}.pdf", f"%PDF {i}".encode())]
                                       for i in range(1, 4)})
    _run(step1, monkeypatch, prov, FakeConn(events))
    for mid in ("m1", "m2", "m3"):
        last_commit_before = max(i for i, e in enumerate(events)
                                 if e == "COMMIT" and i < _label_index(events, mid))
        assert last_commit_before > events.index(("INSERT_INVOICE", mid))


def test_a_failure_on_message_3_leaves_1_and_2_committed_and_labelled(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={f"m{i}": [Att(f"{i}.pdf", f"%PDF {i}".encode())]
                                       for i in range(1, 5)})
    conn = FakeConn(events, fail_insert_for={"m3"})
    _run(step1, monkeypatch, prov, conn)

    committed = {r[1] for r in conn.committed_invoices}
    assert {"m1", "m2", "m4"} <= committed and "m3" not in committed
    assert ("LABEL", "m1") in events and ("LABEL", "m2") in events
    assert ("LABEL", "m3") not in events, "a failed message must NOT be labelled Completed"
    assert any(r[1] == "m3" and r[2] == "error" for r in conn.committed_scan), \
        "the failure is recorded as 'error', which RETRY_RESULTS retries"
    assert ("LABEL", "m4") in events, "the run continues past the bad message"


def test_a_crash_between_commit_and_label_is_healed_next_run(step1, monkeypatch):
    """Label API down after the commit: rows + 'ok' scan row exist, no label.
    The next run sees prior 'ok' and re-applies the label (existing self-heal)."""
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("a.pdf", b"%PDF-1")]}, label_fail={"m1"})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    assert {r[1] for r in conn.committed_invoices} == {"m1"}, "rows survive a label failure"
    assert ("LABEL", "m1") not in events

    events2: list = []
    prov2 = FakeProvider(events2, mails={"m1": [Att("a.pdf", b"%PDF-1")]})
    conn2 = FakeConn(events2, prior={"m1": "ok"})
    _run(step1, monkeypatch, prov2, conn2)
    assert ("LABEL", "m1") in events2
    assert not any(isinstance(e, tuple) and e[0] == "INSERT_INVOICE" for e in events2), \
        "healing re-labels; it must not re-ingest"


def test_dry_run_writes_nothing_and_labels_nothing(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("a.pdf", b"%PDF-1")]})
    _run(step1, monkeypatch, prov, FakeConn(events), dry_run=True)
    assert not any(isinstance(e, tuple) for e in events)


# ── item 2 ───────────────────────────────────────────────────────────────────

def test_a_transient_attachment_error_is_an_error_not_no_pdf(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": TimeoutError("gmail 503")})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    results = [r[2] for r in conn.committed_scan if r[1] == "m1"]
    assert results == ["error"], "must be retried, never recorded as 'skipped'"
    assert ("LABEL", "m1") not in events


def test_collect_attachments_no_longer_swallows_provider_errors(step1):
    class P:
        def fetch_attachments(self, mid):
            raise TimeoutError("boom")
    with pytest.raises(TimeoutError):
        step1.collect_attachments(P(), "m1")


def test_jpg_and_docx_only_message_becomes_a_review_row(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [
        Att("scan.jpg", b"\xff\xd8" + b"x" * 80_000, "image/jpeg"),
        Att("Invoice 11.docx", b"PK" + b"y" * 5000,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ]})
    conn = FakeConn(events)
    store = FakeStore()
    _run(step1, monkeypatch, prov, conn, store=store)

    rows = {r[3][5]: r[3] for r in conn.committed_invoices}
    assert set(rows) == {"scan.jpg", "Invoice 11.docx"}
    for p in rows.values():
        # The fake message's subject is "Invoice", so both are possible bills
        # (tests/unit/test_ap_non_pdf_invoice.py covers the neutral case).
        assert p[8] == "review" and p[9] == "non_pdf_invoice"
        assert "not a PDF" in p[10]
    assert any("scan.jpg" in k for k in store.files), "the file itself is kept for a human"
    log = [r for r in conn.committed_scan if r[1] == "m1"][0]
    assert log[2] == "ok" and log[3].startswith("0 invoice(s) saved")
    assert ("LABEL", "m1") in events


def test_signature_logo_only_message_is_still_no_attachment(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("logo.png", b"\x89PNG" + b"z" * 900, "image/png")]})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    assert [r[2] for r in conn.committed_scan] == ["skipped"]
    assert not conn.committed_invoices


def test_zip_without_a_pdf_is_a_review_row_not_a_vanishing(step1, monkeypatch):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("inv.xlsx", b"data")
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("bundle.zip", buf.getvalue(), "application/zip")]})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    assert [r[3][9] for r in conn.committed_invoices] == ["non_pdf_invoice"]   # subject "Invoice"


# ── item 3 ───────────────────────────────────────────────────────────────────

def test_identical_bytes_are_skipped_but_same_filename_new_bytes_is_ingested(step1, monkeypatch):
    sha = step1.content_sha256(b"%PDF october")
    events: list = []
    prov = FakeProvider(events, mails={
        "m1": [Att("Invoice.pdf", b"%PDF october")],      # re-send of what we hold
        "m2": [Att("Invoice.pdf", b"%PDF november")],     # new month, same filename
    })
    conn = FakeConn(events, hashes={sha: (7, "pending_approval")})
    _run(step1, monkeypatch, prov, conn)
    inserted = {r[1] for r in conn.committed_invoices}
    assert inserted == {"m2"}, "November must not be lost to October's filename"
    # the byte-identical message still completes (and says why it saved nothing)
    note = [r[3] for r in conn.committed_scan if r[1] == "m1"][0]
    assert "duplicate" in note
    assert ("LABEL", "m1") in events


def test_inserted_row_carries_the_hash(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("a.pdf", b"%PDF-xyz")]})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    params = conn.committed_invoices[0][3]
    assert step1.content_sha256(b"%PDF-xyz") in params


# ── item 10 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", [
    "Mon, 30 Mar 2026 18:42:33 -0700",
    "Mon, 30 Mar 2026 18:42:33 -0700 (PDT)",
    "2026-03-31T01:42:33Z",
    "2026-03-31T01:42:33+00:00",
])
def test_email_received_at_is_stored_as_iso_utc(step1, monkeypatch, raw):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("a.pdf", b"%PDF-1")]}, dates={"m1": raw})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    stored = conn.committed_invoices[0][3][4]
    assert re.fullmatch(r"2026-03-31T01:42:33\+00:00", stored), stored


def test_unparseable_date_is_null_not_a_raw_string(step1, monkeypatch):
    events: list = []
    prov = FakeProvider(events, mails={"m1": [Att("a.pdf", b"%PDF-1")]}, dates={"m1": "sometime last week"})
    conn = FakeConn(events)
    _run(step1, monkeypatch, prov, conn)
    assert conn.committed_invoices[0][3][4] is None
