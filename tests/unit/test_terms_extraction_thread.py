"""The background extraction thread must record its failure, never vanish (W6).

`dashboard/blueprints/terms_ingest.py::_run_extraction` runs the whole
register → extract → reconcile → propose pipeline in a **daemon thread**, so
the upload request can return immediately and the review UI polls the document
row for status.

That design has one failure mode that matters: an exception in a daemon thread
goes to stderr and nowhere else. The HTTP request already returned 200, so the
uploader sees success, and the document row sits at `extracting` forever. The
user waits for a review queue that is never coming, and nothing anywhere says
why.

So every path out of that thread must either finish the pipeline or stamp the
row `failed` with a reason.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def mod():
    import dashboard.blueprints.terms_ingest as m
    return m


class _FakeConn:
    """Enough of the connection contract for the 'extracting' stamp."""

    def __init__(self, log):
        self._log = log

    def execute(self, sql, params=None):
        self._log.append((" ".join(sql.split()), params))
        return self

    def fetchone(self):
        return None

    def commit(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _harness(monkeypatch, mod, **overrides):
    """Patch the pipeline so each stage can be made to fail in isolation."""
    import agents.terms_ingestion as ti

    status_calls: list[tuple] = []
    sql_log: list[tuple] = []

    monkeypatch.setattr(mod, "_conn", lambda *a, **k: _FakeConn(sql_log))
    monkeypatch.setattr(ti, "update_doc_status",
                        lambda doc_id, status, error=None: status_calls.append(
                            (doc_id, status, error)))

    doc = ti.Document(id=7, project_co="Acme Solar LLC", category="ppa",
                      filename="PPA.pdf", stored_path="x/PPA.pdf")
    defaults = {
        "find_document": lambda _id: doc,
        "drive_read_bytes": lambda _p: b"%PDF-1.4 bytes",
        "extract_document": lambda d, data: {"fields": {}, "error": None},
        "reconcile_document": lambda d, ex, sib: {"fields": []},
        "propose_fields": lambda d, ex, rec: {"proposals": 0},
    }
    defaults.update(overrides)
    for name, fn in defaults.items():
        monkeypatch.setattr(ti, name, fn)
    return status_calls, sql_log


def _boom(msg):
    def _f(*a, **k):
        raise RuntimeError(msg)
    return _f


# ── Every failing stage lands on the document row ────────────────────────────

@pytest.mark.parametrize("stage", ["extract_document", "reconcile_document",
                                   "propose_fields"])
def test_a_failing_stage_marks_the_document_failed(mod, monkeypatch, stage):
    calls, _ = _harness(monkeypatch, mod, **{stage: _boom(f"{stage} exploded")})

    mod._run_extraction(7)          # must not raise

    assert calls, f"{stage} failed and nothing was recorded on the document row"
    doc_id, status, error = calls[-1]
    assert (doc_id, status) == (7, "failed")
    assert "RuntimeError" in error and f"{stage} exploded" in error, error


def test_the_exception_never_escapes_the_thread(mod, monkeypatch):
    """An escaping exception in a daemon thread prints to stderr and is lost —
    the request already returned 200."""
    _harness(monkeypatch, mod, extract_document=_boom("kaboom"))
    errors: list = []

    def _hook(args):
        errors.append(args.exc_value)

    old, threading.excepthook = threading.excepthook, _hook
    try:
        t = threading.Thread(target=mod._run_extraction, args=(7,), daemon=True)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()
    finally:
        threading.excepthook = old
    assert errors == [], f"exception escaped the thread: {errors}"


def test_empty_source_bytes_are_a_recorded_failure(mod, monkeypatch):
    calls, _ = _harness(monkeypatch, mod, drive_read_bytes=lambda _p: b"")
    mod._run_extraction(7)
    assert calls[-1][:2] == (7, "failed")
    assert "no source bytes" in calls[-1][2]


def test_a_drive_read_error_is_a_recorded_failure(mod, monkeypatch):
    """Drive is the most likely thing to be down, and it fails before any
    Gemini call — so this path must not be the one that leaks."""
    calls, _ = _harness(monkeypatch, mod,
                        drive_read_bytes=_boom("Drive 503"))
    mod._run_extraction(7)
    assert calls[-1][:2] == (7, "failed")
    assert "Drive 503" in calls[-1][2]


# ── The happy path leaves no false failure ───────────────────────────────────

def test_a_clean_run_records_no_failure(mod, monkeypatch):
    calls, sql = _harness(monkeypatch, mod)
    mod._run_extraction(7)
    assert [c for c in calls if c[1] == "failed"] == []
    assert any("status='extracting'" in s for s, _ in sql), \
        "the row must be moved to 'extracting' so the UI can show progress"


def test_a_missing_document_row_does_not_raise(mod, monkeypatch):
    """Nothing to stamp, so nothing is stamped — but it must still not throw."""
    calls, _ = _harness(monkeypatch, mod, find_document=lambda _id: None)
    mod._run_extraction(7)
    assert calls == []


# ── Structural: the thread is a daemon and status is persisted ───────────────

def test_upload_starts_a_daemon_thread():
    """Not a daemon and a hung Gemini call keeps the process alive at shutdown."""
    src = (ROOT / "dashboard" / "blueprints" / "terms_ingest.py").read_text()
    assert "threading.Thread(target=_run_extraction, args=(doc_id,), daemon=True)" in src


def test_the_failure_handler_cannot_itself_raise():
    """update_doc_status touches the database, which is exactly what may be
    broken. The handler's own guard has to be total, or the thread dies on the
    way to reporting that it died."""
    src = (ROOT / "dashboard" / "blueprints" / "terms_ingest.py").read_text()
    body = src[src.index("def _run_extraction"):src.index("# ── Routes")]
    assert body.count("try:") >= 2, "the failure path needs its own try/except"
    assert "except Exception:" in body and "pass" in body


def test_update_doc_status_commits():
    """A pooled connection closed without commit discards the write, so the row
    would stay 'extracting' even though the code 'recorded' a failure."""
    import inspect
    import agents.terms_ingestion as ti
    src = inspect.getsource(ti.update_doc_status)
    assert "with _conn() as conn:" in src, (
        "the context manager is what commits — a bare get_connection() here "
        "would silently discard the failure status"
    )
