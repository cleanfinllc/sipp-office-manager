"""Vendor-report intake must read every page and classify each message once.

Production 2026-09-15..10-01: every daily run logged exactly
``Inbound vendor messages in last 7d: 50`` and ``opened 0 ticket(s)`` — one
unpaginated read, so anything older than the newest 50 was never seen, and the
same 50 were re-sent to Gemini on every run (~2 minutes) because a "not a site
issue" verdict was never recorded.
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "6-vendor-reports.py"


@pytest.fixture(scope="module")
def vr():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("vendor_reports_scan", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def conn():
    from db.connection import get_connection
    try:
        c = get_connection("om")
    except Exception as exc:  # pragma: no cover - environment gate
        pytest.skip(f"om database unreachable: {exc}")
    c.tag = f"zzscan-{uuid.uuid4().hex[:8]}"
    yield c
    c.execute("DELETE FROM om_scan_log WHERE source_id LIKE ?", (c.tag + "%",))
    c.commit()
    c.close()


class _Provider:
    """Two pages, as Gmail/Graph return them: messages + next_page_token."""

    def __init__(self, tag):
        self.pages = {None: ([f"{tag}-1", f"{tag}-2"], "p2"),
                      "p2": ([f"{tag}-3"], None)}
        self.bodies_read: list = []

    def fetch_messages(self, page_token=None, **_k):
        ids, nxt = self.pages[page_token]
        return SimpleNamespace(
            messages=[SimpleNamespace(message_id=i, thread_id="", raw={}) for i in ids],
            next_page_token=nxt)

    def get_message(self, msg_id, include_body=False):
        self.bodies_read.append(msg_id)
        return SimpleNamespace(subject=f"Newsletter {msg_id}", from_="x@example.com",
                               body="Monthly newsletter, nothing broken.")


def _stub(monkeypatch, vr, verdict):
    calls: list = []

    def _classify(subject, sender, body):
        calls.append(subject)
        return verdict

    monkeypatch.setattr(vr, "classify", _classify)
    monkeypatch.setattr(vr, "internal_domain", lambda: "")
    monkeypatch.setattr(vr, "_monitoring_domains", lambda _c: [])
    return calls


def test_reads_every_page(vr, conn, monkeypatch):
    _stub(monkeypatch, vr, {"is_site_issue": False, "reason": "newsletter"})
    p = _Provider(conn.tag)
    vr.scan(conn, p, days=7, min_confidence=0.6, dry_run=False)
    assert p.bodies_read == [f"{conn.tag}-1", f"{conn.tag}-2", f"{conn.tag}-3"]


def test_a_verdict_is_recorded_and_not_re_classified(vr, conn, monkeypatch):
    calls = _stub(monkeypatch, vr, {"is_site_issue": False, "reason": "newsletter"})
    vr.scan(conn, _Provider(conn.tag), days=7, min_confidence=0.6, dry_run=False)
    assert len(calls) == 3
    vr.scan(conn, _Provider(conn.tag), days=7, min_confidence=0.6, dry_run=False)
    assert len(calls) == 3, "second run re-classified already-decided messages"
    n = conn.execute("SELECT COUNT(*) AS n FROM om_scan_log WHERE source_id LIKE ? "
                     "AND result = 'not_site_issue'", (conn.tag + "%",)).fetchone()["n"]
    assert n == 3


def test_a_failed_classification_is_retried(vr, conn, monkeypatch):
    calls = _stub(monkeypatch, vr, None)
    vr.scan(conn, _Provider(conn.tag), days=7, min_confidence=0.6, dry_run=False)
    vr.scan(conn, _Provider(conn.tag), days=7, min_confidence=0.6, dry_run=False)
    assert len(calls) == 6


def test_dry_run_records_nothing(vr, conn, monkeypatch):
    _stub(monkeypatch, vr, {"is_site_issue": False})
    vr.scan(conn, _Provider(conn.tag), days=7, min_confidence=0.6, dry_run=True)
    n = conn.execute("SELECT COUNT(*) AS n FROM om_scan_log WHERE source_id LIKE ?",
                     (conn.tag + "%",)).fetchone()["n"]
    assert n == 0
