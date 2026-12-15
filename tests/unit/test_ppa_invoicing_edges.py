"""PPA invoicing edges (WS9 items 3-6).

Step 3 drives a FAKE mail provider (no Gmail) and fake DB helpers (no
Postgres). The fake provider's search is deliberately LOOSE, like the real
``subject:"..."`` operator: it returns every message that merely contains the
phrase, so exact-subject matching is what the tests actually exercise.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ppa-invoicing" / "scripts"
STEP3 = SCRIPTS / "3-download-and-send-invoices.py"
STEP4 = SCRIPTS / "4-archive-invoices.py"
STEP2 = SCRIPTS / "2-process-uptime-report.py"

SEPT = date(2026, 9, 1)
TEMPLATE = "{llc} PPA Invoice - {{month}} {{year}}"
ALPHA = "Alpha Solar LLC"
BRAVO = "Bravo Solar LLC"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(SCRIPTS))
    return mod


@pytest.fixture(scope="module")
def step3():
    return load(STEP3, "ppa_step3_under_test")


@pytest.fixture(scope="module")
def step4():
    return load(STEP4, "ppa_step4_under_test")


def subj(llc: str, month="September", year="2026") -> str:
    return f"{llc} PPA Invoice - {month} {year}"


class FakeMail:
    """list_drafts / fetch_messages(folder_scope=...) / create_draft, loose search."""

    def __init__(self, drafts=(), sent=(), fail_sent=False, fail_drafts=False):
        self.drafts = [SimpleNamespace(subject=s, draft_id=f"r{i}") for i, s in enumerate(drafts)]
        self.sent = [SimpleNamespace(subject=s, message_id=f"m{i}") for i, s in enumerate(sent)]
        self.fail_sent, self.fail_drafts = fail_sent, fail_drafts
        self.created = []

    @staticmethod
    def _phrase(query):
        return query.split('subject:"', 1)[1].rsplit('"', 1)[0]

    def list_drafts(self, query="", max_results=50):
        if self.fail_drafts:
            raise RuntimeError("503 backend error")
        phrase = self._phrase(query)
        return [d for d in self.drafts if phrase in d.subject]

    def fetch_messages(self, query="", max_results=50, folder_scope="default", **kw):
        if self.fail_sent:
            raise RuntimeError("503 backend error")
        assert folder_scope == "sent", "the sent-copy probe must search the Sent folder"
        phrase = self._phrase(query)
        return SimpleNamespace(messages=[m for m in self.sent if phrase in m.subject])

    def create_draft(self, to, subject, body, attachments=None, cc=None, **kw):
        self.created.append({"to": to, "subject": subject})
        return SimpleNamespace(draft_id=f"new{len(self.created)}")


class BlankHitMail(FakeMail):
    """A provider that swallowed a per-message hydration error: the search hit
    is returned, but as a stub whose subject is "" (or None)."""

    def __init__(self, blank_draft=False, blank_sent=False, blank=None, **kw):
        super().__init__(**kw)
        self.blank_draft, self.blank_sent, self.blank = blank_draft, blank_sent, blank

    def list_drafts(self, query="", max_results=50):
        hits = super().list_drafts(query, max_results)
        if self.blank_draft:
            hits = hits + [SimpleNamespace(subject=self.blank, draft_id="rX")]
        return hits

    def fetch_messages(self, query="", max_results=50, folder_scope="default", **kw):
        page = super().fetch_messages(query, max_results, folder_scope, **kw)
        if self.blank_sent:
            page.messages.append(SimpleNamespace(subject=self.blank, message_id="mX"))
        return page


# ── item 3: draft_disposition ────────────────────────────────────────────────

class TestDraftDisposition:
    def test_a_live_draft(self, step3):
        d = step3.draft_disposition(FakeMail(drafts=[subj(ALPHA)]), subj(ALPHA))
        assert (d.state, d.ref) == ("draft", "r0")

    def test_no_draft_but_exact_subject_in_sent_is_sent(self, step3):
        d = step3.draft_disposition(FakeMail(sent=[subj(ALPHA)]), subj(ALPHA))
        assert (d.state, d.ref) == ("sent", "m0")

    def test_nothing_anywhere_is_gone(self, step3):
        assert step3.draft_disposition(FakeMail(), subj(ALPHA)).state == "gone"

    def test_a_sibling_whose_subject_merely_contains_ours_is_not_ours(self, step3):
        """Two LLCs whose subjects differ only by a trailing token. The provider's
        phrase search returns the sibling for our query; exact comparison must
        refuse it both in Sent and in drafts."""
        ours = subj("Fairhaven Solar")
        sibling = ours + " II"          # token suffix, e.g. a second LLC / a resend
        mail = FakeMail(drafts=[sibling], sent=[sibling])
        assert step3.draft_disposition(mail, ours).state == "gone"
        assert step3.draft_disposition(mail, sibling).state == "draft"

    def test_a_lookup_error_is_unknown_never_gone(self, step3):
        """A transient Gmail failure must not be read as 'nothing sent'."""
        assert step3.draft_disposition(FakeMail(fail_drafts=True), subj(ALPHA)).state == "unknown"
        assert step3.draft_disposition(FakeMail(fail_sent=True), subj(ALPHA)).state == "unknown"


    @pytest.mark.parametrize("blank", ["", None, "   "])
    @pytest.mark.parametrize("where", ["blank_draft", "blank_sent"])
    def test_a_hit_with_an_empty_subject_is_unknown_never_gone(self, step3, where, blank):
        """The hit that could not be read may be OUR draft / OUR sent copy."""
        mail = BlankHitMail(blank=blank, **{where: True})
        d = step3.draft_disposition(mail, subj(ALPHA))
        assert d.state == "unknown"
        assert "EMPTY subject" in d.reason

    def test_an_exact_match_still_wins_over_an_unreadable_sibling_hit(self, step3):
        mail = BlankHitMail(blank="", blank_draft=True, sent=[subj(ALPHA)])
        assert step3.draft_disposition(mail, subj(ALPHA)).state == "sent"
        mail = BlankHitMail(blank="", blank_sent=True, drafts=[subj(ALPHA)])
        assert step3.draft_disposition(mail, subj(ALPHA)).state == "draft"


# ── step 3 main(): the customer-facing duplicate ─────────────────────────────

def run_step3(step3, monkeypatch, tmp_path, *, mail, db_rows=None, invoice_map=None,
              llc_configs=None, wrong_period=(), analyses=None, extra_downloads=(), missing=()):
    invoice_map = invoice_map if invoice_map is not None else {"Alpha Prefix": ALPHA}
    llc_configs = llc_configs if llc_configs is not None else {
        ALPHA: {"to": ["ap@customer.example"], "cc": [], "contact_name": "Pat",
                "subject_template": TEMPLATE.format(llc=ALPHA)}}
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(exist_ok=True)

    def make_pdf(llc, month="09"):
        p = tmp_path / f"2026-{month}-01-2026-{month}-30_{llc} PPA Invoice.pdf"
        p.write_bytes(b"%PDF-1.4 fake")
        return p

    downloads = {llc: [make_pdf(llc)] for llc in list(invoice_map.values()) + list(extra_downloads)}
    for llc in wrong_period:
        downloads[llc] = [make_pdf(llc, "08")]            # file names AUGUST
    for llc in missing:
        downloads.pop(llc)

    upserts = []
    email_cfg = {"llcs": llc_configs, "body_template": "Hi {contact_name} {month} {year} "
                 "{project_co} {invoice_filename} {sender_name} {company_name} "
                 "{sender_email} {sender_phone}", "notification_email": "ops@example.test"}
    monkeypatch.setattr(step3, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(step3, "load_config",
                        lambda: ({"invoice_to_llc": invoice_map}, email_cfg))
    monkeypatch.setattr(step3, "get_mail_provider", lambda purpose=None: mail)
    monkeypatch.setattr(step3, "search_invoice_emails",
                        lambda *a, **k: {llc: object() for llc in downloads})
    monkeypatch.setattr(step3, "download_all_invoices", lambda *a, **k: downloads)
    monkeypatch.setattr(step3, "analyse_all_invoices",
                        lambda *a, **k: analyses or {l: {"ok": True} for l in downloads})
    monkeypatch.setattr(step3, "load_month_drafts", lambda month: db_rows or {})
    monkeypatch.setattr(step3, "upsert_invoice_draft",
                        lambda month, llc, **kw: upserts.append((llc, kw)))
    monkeypatch.setattr(sys, "argv", ["3-download-and-send-invoices.py", "--month", "2026-09"])
    rc = step3.main()
    results = json.loads((dl_dir / "2026-09_invoice_results.json").read_text())
    dmap_path = dl_dir / "2026-09_invoice_downloads.json"
    dmap = json.loads(dmap_path.read_text()) if dmap_path.exists() else None
    return SimpleNamespace(rc=rc, results=results, upserts=upserts, dmap=dmap, mail=mail)


class TestSentInvoiceIsNeverRedrafted:
    def test_draft_gone_and_in_sent_marks_sent_and_does_not_redraft(self, step3, monkeypatch, tmp_path):
        """THE customer-facing duplicate. Run 1 drafted the invoice (DB row
        'draft'); the human sent it, so the Gmail draft is gone. The re-run the
        status email asks for used to create a second draft."""
        mail = FakeMail(drafts=[], sent=[subj(ALPHA)])
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail,
                        db_rows={ALPHA: {"status": "draft", "gmail_draft_id": "r9"}})
        assert mail.created == [], "an already-sent invoice was drafted again"
        assert out.results[ALPHA]["status"] == "SENT"
        sent = [kw for llc, kw in out.upserts if kw.get("status") == "sent"]
        assert len(sent) == 1 and sent[0]["message_id"] == "m0"
        assert out.rc == 0

    def test_no_db_row_at_all_but_in_sent(self, step3, monkeypatch, tmp_path):
        mail = FakeMail(sent=[subj(ALPHA)])
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail)
        assert mail.created == []
        assert [kw["status"] for _, kw in out.upserts] == ["sent"]

    def test_db_sent_row_is_final(self, step3, monkeypatch, tmp_path):
        mail = FakeMail()
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail,
                        db_rows={ALPHA: {"status": "sent", "gmail_message_id": "m77"}})
        assert mail.created == [] and out.upserts == []
        assert out.results[ALPHA]["status"] == "SENT"

    def test_sibling_llc_sent_copy_does_not_suppress_our_draft(self, step3, monkeypatch, tmp_path):
        mail = FakeMail(sent=[subj(ALPHA) + " II"])
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail)
        assert [m["subject"] for m in mail.created] == [subj(ALPHA)]
        assert out.results[ALPHA]["status"] == "DRAFT"

    def test_genuinely_new_invoice_is_drafted_once(self, step3, monkeypatch, tmp_path):
        mail = FakeMail()
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail)
        assert len(mail.created) == 1
        assert [kw["status"] for _, kw in out.upserts] == ["draft"]
        assert out.rc == 0

    def test_mailbox_lookup_failure_does_not_draft(self, step3, monkeypatch, tmp_path):
        mail = FakeMail(fail_sent=True)
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail)
        assert mail.created == []
        assert out.results[ALPHA]["status"] == "NOT_DRAFTED"
        assert out.rc == 2


    def test_an_unreadable_sent_hit_does_not_draft_a_duplicate(self, step3, monkeypatch, tmp_path):
        """The sent copy came back with subject "" (hydration error swallowed by
        the provider). Read as "gone", that drafted the invoice a second time."""
        mail = BlankHitMail(blank="", blank_sent=True)
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail)
        assert mail.created == [], "a duplicate customer-facing draft was created"
        assert out.results[ALPHA]["status"] == "NOT_DRAFTED"
        assert "EMPTY subject" in out.results[ALPHA]["reason"]
        assert out.rc == 2


# ── item 5: an LLC cannot silently go uninvoiced ─────────────────────────────

class TestNoLlcIsSilentlySkipped:
    def test_invoice_mapped_llc_without_email_config_is_reported_and_exits_2(
            self, step3, monkeypatch, tmp_path):
        mail = FakeMail()
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail,
                        invoice_map={"Alpha Prefix": ALPHA, "Bravo Prefix": BRAVO})
        assert out.results[BRAVO]["status"] == "NOT_DRAFTED"
        assert "email" in out.results[BRAVO]["reason"].lower()
        assert [m["subject"] for m in mail.created] == [subj(ALPHA)]
        assert out.rc == 2

    def test_empty_to_is_not_counted_as_a_draft(self, step3, monkeypatch, tmp_path):
        mail = FakeMail()
        cfgs = {ALPHA: {"to": [], "cc": ["cc@customer.example"], "contact_name": "Pat",
                        "subject_template": TEMPLATE.format(llc=ALPHA)}}
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail, llc_configs=cfgs)
        assert mail.created == [], "a draft with no recipient was created"
        assert out.results[ALPHA]["status"] == "NOT_DRAFTED"
        assert out.rc == 2

    def test_a_missing_source_invoice_exits_2(self, step3, monkeypatch, tmp_path):
        mail = FakeMail()
        cfgs = {l: {"to": ["x@x.example"], "cc": [], "contact_name": "P",
                    "subject_template": TEMPLATE.format(llc=l)} for l in (ALPHA, BRAVO)}
        out = run_step3(step3, monkeypatch, tmp_path, mail=mail, llc_configs=cfgs,
                        invoice_map={"Alpha Prefix": ALPHA, "Bravo Prefix": BRAVO},
                        missing=[BRAVO])
        assert out.results[BRAVO]["status"] == "MISSING"
        assert out.rc == 2

    def test_invoice_health_counts_every_undrafted_llc(self, step3):
        h = step3.invoice_health(
            {"A": ALPHA, "B": BRAVO, "C": "Charlie Solar LLC"},
            downloads={ALPHA: ["x"], BRAVO: ["y"]},
            wrong_period={BRAVO: "invoice file is for 2026-08"}, not_drafted={})
        assert h.failed == 2 and h.exit_code() == 2          # Bravo wrong period, Charlie missing
        ok = step3.invoice_health({"A": ALPHA}, {ALPHA: ["x"]}, {}, {})
        assert ok.exit_code() == 0


# ── item 4: wrong-period PDF is neither drafted nor archived ─────────────────

class TestWrongPeriodIsNotArchived:
    def test_step3_keeps_the_wrong_period_llc_out_of_the_download_map(
            self, step3, monkeypatch, tmp_path):
        mail = FakeMail()
        out = run_step3(
            step3, monkeypatch, tmp_path, mail=mail,
            invoice_map={"Alpha Prefix": ALPHA, "Bravo Prefix": BRAVO},
            llc_configs={l: {"to": ["x@x.example"], "cc": [], "contact_name": "P",
                             "subject_template": TEMPLATE.format(llc=l)} for l in (ALPHA, BRAVO)},
            wrong_period=[BRAVO])
        assert BRAVO not in out.dmap, "the August PDF would be archived as September"
        assert ALPHA in out.dmap
        assert out.results[BRAVO]["status"] == "NOT_DRAFTED"
        assert [m["subject"] for m in mail.created] == [subj(ALPHA)]
        assert out.rc == 2

    def test_step4_refuses_a_source_file_for_another_month(self, step4, monkeypatch, tmp_path):
        august = tmp_path / "2026-08-01-2026-08-31_Bravo PPA Invoice.pdf"
        august.write_bytes(b"%PDF")
        archived = []
        monkeypatch.setattr(step4, "load_archive_config",
                            lambda: ({BRAVO: {"base_path": str(tmp_path / "arch")}}, "%B %Y"))
        monkeypatch.setattr(step4, "load_download_map", lambda m: {BRAVO: [august]})
        monkeypatch.setattr(step4, "_archive_file", lambda *a, **k: archived.append(a) or True)
        monkeypatch.setattr(step4, "_remove_stale_copies", lambda *a, **k: [])
        monkeypatch.setattr(step4, "upsert_invoice_archive", lambda *a, **k: None)
        res = step4.archive_invoices(SEPT, dry_run=False)
        assert archived == [], "an August invoice was filed under September's name"
        assert res["copied"] == [] and len(res["errors"]) == 1
        assert "2026-08" in res["errors"][0][2]

    def test_step4_still_archives_the_right_month_and_unprefixed_names(
            self, step4, monkeypatch, tmp_path):
        good = tmp_path / "2026-09-01-2026-09-30_Alpha PPA Invoice.pdf"
        bare = tmp_path / "Alpha PPA Invoice.pdf"
        for f in (good, bare):
            f.write_bytes(b"%PDF")
        archived = []
        monkeypatch.setattr(step4, "load_archive_config",
                            lambda: ({ALPHA: {"base_path": str(tmp_path / "arch")}}, "%B %Y"))
        monkeypatch.setattr(step4, "load_download_map", lambda m: {ALPHA: [good, bare]})
        monkeypatch.setattr(step4, "_archive_file", lambda *a, **k: archived.append(a) or True)
        monkeypatch.setattr(step4, "_remove_stale_copies", lambda *a, **k: [])
        monkeypatch.setattr(step4, "upsert_invoice_archive", lambda *a, **k: None)
        res = step4.archive_invoices(SEPT, dry_run=False)
        assert len(archived) == 2 and res["errors"] == []

    def test_double_prefixed_name_with_a_stale_month_is_refused(self, step4):
        name = "2026-09-01-2026-09-30_2026-08-01-2026-08-31_Bravo PPA Invoice.pdf"
        assert step4.source_period_mismatch(name, SEPT) is not None


# ── item 6: a site with no uptime values must not abort the run ──────────────

def _uptime_workbook(path: Path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet 1"
    # Site A: two inverters, three days of data.
    ws.cell(1, 2, "Site A")
    ws.cell(1, 3, "Site A")
    ws.cell(2, 2, "Inverter 1 Uptime")
    ws.cell(2, 3, "Inverter 2 Uptime")
    for i, (d, a, b) in enumerate([("2026-09-01", 100.0, 99.0), ("2026-09-02", 98.0, 100.0),
                                   ("2026-09-03", 100.0, 100.0)]):
        ws.cell(4 + i, 1, d)
        ws.cell(4 + i, 2, a)
        ws.cell(4 + i, 3, b)
    # Site B: header and column names but every value blank (comms down all month).
    ws.cell(9, 2, "Site B")
    ws.cell(9, 3, "Site B")
    ws.cell(10, 2, "Inverter 1 Uptime")
    ws.cell(10, 3, "Inverter 2 Uptime")
    for i, d in enumerate(["2026-09-01", "2026-09-02"]):
        ws.cell(12 + i, 1, d)
    wb.save(path)


class TestSiteWithNoUptimeValues:
    def test_one_blank_site_does_not_abort_and_is_reported(self, tmp_path):
        src = tmp_path / "2026-09_site_uptime_report.xlsx"
        _uptime_workbook(src)
        out_dir = tmp_path / "processed"
        r = subprocess.run(
            [sys.executable, str(STEP2), "--input", str(src), "--output-dir", str(out_dir), "--no-db"],
            capture_output=True, text=True, timeout=120, cwd=str(SCRIPTS))
        assert r.returncode == 0, r.stderr[-800:] + r.stdout[-400:]
        assert "Site B" in r.stdout and "NO uptime values" in r.stdout
        meta = json.loads((out_dir / "2026-09_processing_metadata.json").read_text())
        assert meta["sites_without_uptime_data"] == ["Site B"]
        assert {s["site"] for s in meta["site_results"]} == {"Site A", "Site B"}

    def test_format_helper(self):
        mod = load(STEP2, "ppa_step2_under_test")
        assert mod.format_avg_uptime(None) == "n/a"
        assert mod.format_avg_uptime(99.12345) == "99.1235%"
