"""PPA invoicing must draft and file the TARGET month's invoice — or nothing.

2026-10-02, September run: four LLCs' September source invoices were stuck in
spam. The pipeline still drafted all eight emails:
- the fallback search started on Sep 1, when August's invoice arrives;
- it took the newest match, which was our OWN Sep 3 "… - August 2026" email
  (excluding our domain is not a fix: the source arrives via a Google Group
  that rewrites the sender onto our own domain);
- the period check accepted any date containing the year, so August passed;
- the archive prepended September's prefix to the August file name, and wrote
  it to GCS — the archive had not reached the Drive billing folders since the
  2026-08-14 cloud cutover;
- after the bad drafts were deleted, a stale invoice_drafts row skipped every
  LLC on the re-run.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ppa-invoicing" / "scripts"
SEPT = date(2026, 9, 1)


def _load(name, filename):
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def s3():
    return _load("ppa_step3", "3-download-and-send-invoices.py")


@pytest.fixture(scope="module")
def s4():
    return _load("ppa_step4", "4-archive-invoices.py")


# ── period check ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("start,end", [
    ("August1,2026", "August31,2026"),      # the 2026-10-02 case
    ("8/1/2026", "8/31/2026"),
    ("September1,2025", "September30,2025"),  # right month, wrong year
])
def test_a_different_period_fails(s3, start, end):
    ok, _ = s3._billing_period_ok({"p1_start_date": start, "p1_end_date": end}, SEPT)
    assert ok is False


@pytest.mark.parametrize("start,end", [
    ("September1,2026", "September30,2026"),
    ("September 1, 2026", "September 30, 2026"),
    ("9/1/2026", "9/30/2026"),
])
def test_the_target_period_passes(s3, start, end):
    assert s3._billing_period_ok({"p1_start_date": start, "p1_end_date": end}, SEPT)[0]


def test_absent_dates_do_not_false_flag(s3):
    assert s3._billing_period_ok({}, SEPT) == (True, "not found")


def test_filename_names_the_wrong_month(s3):
    assert s3.filename_period_mismatch("2026-08-01-2026-08-31_NVSD PPA Invoice.pdf", SEPT)
    assert s3.filename_period_mismatch("2026-09-01-2026-09-30_NVSD PPA Invoice.pdf", SEPT) is None
    assert s3.filename_period_mismatch("NVSD PPA Invoice.pdf", SEPT) is None


# ── search ──────────────────────────────────────────────────────────────────

class _Client:
    def __init__(self, tight=(), wide=()):
        self.calls, self.tight, self.wide = [], list(tight), list(wide)

    def fetch_messages(self, **k):
        self.calls.append(k)
        hits = self.tight if len(self.calls) == 1 else self.wide
        return SimpleNamespace(messages=hits)


def _m(subject):
    return SimpleNamespace(subject=subject, message_id=subject)


def test_fallback_window_skips_last_months_delivery(s3):
    c = _Client(tight=[], wide=[])
    s3.search_invoice_emails(c, {"NVSD PPA Invoice": "Maplewood"}, SEPT, {}, {})
    assert len(c.calls) == 2
    # August's invoice arrives on Sep 1; the fallback must start well after it.
    assert c.calls[1]["after"] >= "2026/09/26"


def test_source_is_picked_by_stated_period_not_sender(s3):
    """The real 2026-10-02 inbox, newest first. The Stem source arrives via the
    Operations group (our own domain), so sender cannot be the discriminator."""
    msgs = [_m("NVSD PPA Invoice - September 2026"),          # our own draft/outbound
            _m("NVSD PPA Invoice - 9/1/2026 to 9/30/2026"),   # the source
            _m("NVSD PPA Invoice - August 2026"),             # our Sep 3 send (August PDF)
            _m("NVSD PPA Invoice - 8/1/2026 to 8/31/2026")]
    assert s3.pick_source_message(msgs, SEPT).subject.endswith("9/1/2026 to 9/30/2026")


def test_only_other_months_and_our_own_mail_means_missing(s3):
    """The spam case: September's source absent — report missing, draft nothing."""
    msgs = [_m("NVSD PPA Invoice - August 2026"),
            _m("NVSD PPA Invoice - 8/1/2026 to 8/31/2026")]
    assert s3.pick_source_message(msgs, SEPT) is None


def test_a_subject_without_a_period_is_a_last_resort(s3):
    assert s3.pick_source_message([_m("NVSD PPA Invoice")], SEPT).subject == "NVSD PPA Invoice"
    assert s3.subject_period_ok("NVSD PPA Invoice - 9/1/2025 to 9/30/2025", SEPT) is False


def test_search_uses_the_selection(s3):
    c = _Client(tight=[_m("X - August 2026"), _m("X - 9/1/2026 to 9/30/2026")])
    found = s3.search_invoice_emails(c, {"X": "LLC"}, SEPT, {}, {})
    assert found["LLC"].subject == "X - 9/1/2026 to 9/30/2026"


# ── stale DB draft row ──────────────────────────────────────────────────────

def test_a_deleted_gmail_draft_is_not_trusted(s3):
    """A DB 'draft' row only counts while the Gmail draft exists; with the draft
    gone AND nothing in Sent the disposition is 'gone' (redraft). The Sent leg
    is covered in test_ppa_invoicing_edges.py."""
    subject = "NVSD PPA Invoice - September 2026"
    gone = SimpleNamespace(list_drafts=lambda **k: [],
                           fetch_messages=lambda **k: SimpleNamespace(messages=[]))
    there = SimpleNamespace(list_drafts=lambda **k: [
        SimpleNamespace(subject=subject, draft_id="r1")])
    assert s3.draft_disposition(gone, subject).state == "gone"
    assert s3.draft_disposition(there, subject).state == "draft"


def test_a_gmail_error_trusts_the_db_rather_than_duplicating(s3):
    def boom(**k):
        raise RuntimeError("quota")
    d = s3.draft_disposition(SimpleNamespace(list_drafts=boom), "NVSD PPA Invoice - September 2026")
    assert d.state == "unknown"   # the caller must not draft on 'unknown'


def test_wrong_period_refusal_and_stale_row_check_are_wired_into_the_draft_loop(s3):
    src = (SCRIPTS / "3-download-and-send-invoices.py").read_text()
    loop = src[src.index("# ── D: Compose and draft one email per LLC"):]
    assert loop.index("filename_period_mismatch(") < loop.index("create_gmail_draft(")
    assert loop.index("draft_disposition(") < loop.index("create_gmail_draft(")


# ── archive ─────────────────────────────────────────────────────────────────

def test_canonical_name_never_stacks_periods(s4):
    p = "2026-09-01-2026-09-30_"
    assert s4.canonical_name("2026-08-01-2026-08-31_NVSD PPA Invoice.pdf", p) == \
        "2026-09-01-2026-09-30_NVSD PPA Invoice.pdf"
    assert s4.canonical_name("NVSD PPA Invoice.pdf", p) == p + "NVSD PPA Invoice.pdf"
    assert s4.canonical_name(p + "NVSD PPA Invoice.pdf", p) == p + "NVSD PPA Invoice.pdf"


def test_stale_copies_are_the_same_invoice_under_another_period(s4):
    existing = ["2026-09-01-2026-09-30_NVSD PPA Invoice.pdf",
                "2026-09-01-2026-09-30_2026-08-01-2026-08-31_NVSD PPA Invoice.pdf",
                "2026-09-01-2026-09-30_Uptime Report.xlsx",
                "notes.txt"]
    assert s4.stale_copies(existing, "2026-09-01-2026-09-30_NVSD PPA Invoice.pdf") == [
        "2026-09-01-2026-09-30_2026-08-01-2026-08-31_NVSD PPA Invoice.pdf"]


def test_archive_goes_to_drive_even_when_the_data_bucket_is_set(s4, monkeypatch, tmp_path):
    """Every Cloud Run job sets GCS_BUCKET; storage.json says Drive."""
    monkeypatch.setattr(s4, "_GCS_BUCKET", "data-bucket")
    monkeypatch.setattr(s4, "_ON_CLOUD", True)
    monkeypatch.setattr(s4, "_STORAGE_CFG", {"backend": "gdrive"})
    monkeypatch.setattr(s4, "_STORAGE_BACKEND", "gdrive")
    written = {}

    class _Store:
        def write_bytes(self, path, data):
            written[path] = data

    import core.providers.storage.factory as factory
    monkeypatch.setattr(factory, "get_storage_provider", lambda cfg=None: _Store())
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF")
    assert s4._archive_file(src, "Project Construction and Operations/X/PPA Billing/September 2026",
                            "2026-09-01-2026-09-30_a.pdf")
    assert list(written) == [
        "Project Construction and Operations/X/PPA Billing/September 2026/2026-09-01-2026-09-30_a.pdf"]


# ── status report ───────────────────────────────────────────────────────────

@pytest.fixture()
def pipeline(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["run-pipeline.py", "--month", "2026-09"])
    mod = _load("ppa_pipeline", "run-pipeline.py")
    (tmp_path / "downloads").mkdir()
    monkeypatch.setattr(mod, "PROJECT_DIR", tmp_path)
    return mod, tmp_path


def _results(tmp_path, data):
    import json
    (tmp_path / "downloads" / "2026-09_invoice_results.json").write_text(json.dumps(data))


def test_report_reads_per_llc_results_not_a_log_nobody_writes(pipeline):
    mod, tmp = pipeline
    _results(tmp, {"Riverton": {"status": "DRAFT"},
                   "Maplewood": {"status": "MISSING", "reason": "no source invoice"},
                   "Fairhaven": {"status": "NOT_DRAFTED", "reason": "invoice file is for 2026-08"}})
    data = mod._collect_pipeline_data()
    assert data["llc_draft_status"] == {"Riverton": "DRAFT", "Maplewood": "MISSING",
                                        "Fairhaven": "NOT_DRAFTED"}
    assert set(data["incomplete"]) == {"Maplewood", "Fairhaven"}
    html = mod._build_status_html({1: {"ran": True, "ok": True}}, mod.datetime.now(), True, data)
    assert "Not Drafted (2)" in html and "invoice file is for 2026-08" in html


def _sent_subject(mod, monkeypatch):
    sent = {}

    class _C:
        def send_message(self, to, subject, body, **k):
            sent["subject"] = subject
            return "id"

    monkeypatch.setattr(mod, "get_mail_provider", lambda **k: _C())
    cfg = mod.PROJECT_DIR / "llc-email-config.json"
    cfg.write_text('{"notification_email": "ops@example.com"}')
    monkeypatch.setattr(mod, "EMAIL_CONFIG_JSON", cfg)
    mod._send_status_email({1: {"ran": True, "ok": True}}, mod.datetime.now(), True)
    return sent["subject"]


def test_subject_says_incomplete_when_an_llc_was_not_drafted(pipeline, monkeypatch):
    mod, tmp = pipeline
    _results(tmp, {"Riverton": {"status": "DRAFT"}, "Maplewood": {"status": "MISSING"}})
    assert "INCOMPLETE — 1 LLC(s) not drafted" in _sent_subject(mod, monkeypatch)


def test_subject_says_complete_when_every_llc_is_drafted(pipeline, monkeypatch):
    mod, tmp = pipeline
    _results(tmp, {"Riverton": {"status": "DRAFT"}, "Maplewood": {"status": "SKIPPED"}})
    _uptime_sidecar(tmp, [])
    assert _sent_subject(mod, monkeypatch).endswith("— Complete")


def _uptime_sidecar(tmp, site_results):
    import json as _json
    (tmp / "processed").mkdir(exist_ok=True)
    (tmp / "processed" / "2026-09_processing_metadata.json").write_text(
        _json.dumps({"site_results": site_results}))


def test_subject_carries_the_uptime_billing_flag(pipeline, monkeypatch):
    """Every LLC drafted and every PDF check passed is still not "Complete,
    nothing to look at" when a site sat under 10% uptime for a day."""
    mod, tmp = pipeline
    _results(tmp, {"Riverton": {"status": "DRAFT"}})
    _uptime_sidecar(tmp, [{"site": "Dead Site", "llc": "Riverton", "billing_issue": True,
                           "billing_issue_days": [["09/14/2026", 0.0]]}])
    subject = _sent_subject(mod, monkeypatch)
    assert "Complete — CHECK BILLING: 1 site(s)" in subject
    html = mod._build_status_html({1: {"ran": True, "ok": True}}, mod.datetime.now(),
                                  True, mod._collect_pipeline_data())
    assert "Dead Site" in html and "09/14/2026" in html


def test_subject_says_uptime_not_checked_when_the_sidecar_is_missing(pipeline, monkeypatch):
    mod, tmp = pipeline
    _results(tmp, {"Riverton": {"status": "DRAFT"}})
    assert _sent_subject(mod, monkeypatch).endswith("— uptime not checked")
