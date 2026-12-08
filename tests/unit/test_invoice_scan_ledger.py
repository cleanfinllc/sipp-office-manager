"""fetch-new-invoices: duplicates, the scan log, re-extraction, per-file isolation.

Production shape (read-only observation, WS6 item 3): one vendor bill — vendor
"BLE", dated 2026-03-30, $280 — sits in invoice_history twice, as invoice 4778
and as 500566. The extraction prompt asks for "invoice OR reference number", the
two PDF copies surface different ones, and UNIQUE(vendor, invoice_num, date)
cannot see through that. Nothing here touches a real database: sqlite stands in
for invoice_history / invoice_scan_log / invoice_issues.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.run_health import RunHealth  # noqa: E402
from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "fetch-new-invoices.py"


@pytest.fixture(scope="module")
def fni():
    return load_script(SCRIPT, "fetch_new_invoices_under_test")


DDL = """
CREATE TABLE invoice_history (
    invoice_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_co TEXT NOT NULL, project_short TEXT, vendor_name TEXT NOT NULL,
    invoice_num TEXT, invoice_date TEXT, year INTEGER, amount_usd REAL NOT NULL,
    cost_type TEXT NOT NULL, notes TEXT, source TEXT NOT NULL, pdf_path TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    UNIQUE(vendor_name, invoice_num, invoice_date)
);
CREATE TABLE invoice_scan_log (
    scan_id INTEGER PRIMARY KEY AUTOINCREMENT, file_key TEXT NOT NULL UNIQUE,
    content_sha256 TEXT, vendor_name TEXT, outcome TEXT NOT NULL, invoice_id INTEGER,
    detail TEXT, scanned_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE invoice_issues (
    issue_id INTEGER PRIMARY KEY AUTOINCREMENT, file_key TEXT NOT NULL UNIQUE,
    folder TEXT, filename TEXT, project TEXT, project_co TEXT, vendor_name TEXT,
    invoice_date TEXT, amount_usd REAL, cost_type TEXT, issue_types TEXT NOT NULL,
    action TEXT, llm_suggestion TEXT, status TEXT NOT NULL DEFAULT 'open',
    first_seen TEXT DEFAULT CURRENT_TIMESTAMP, last_seen TEXT, resolved_at TEXT
);
"""

CONFIG = {"paths": {"vendor_type_map": {}, "cost_types": ["Repairs", "Vegetation"],
                    "no_invoice_num_ok": [], "invoice_folder_prefix": "OM - "}}


class FakeStore:
    """Minimal storage provider: files are {path: bytes}; one folder."""

    def __init__(self, tmp_path, files, folder="OM - Alpha - BLE"):
        self.tmp, self.files, self.folder = tmp_path, files, folder
        self.fail_download = set()
        self.fail_list = set()

    def exists(self, path):
        return True

    def list_folders(self, path):
        return [{"name": self.folder, "path": f"Invoices/{self.folder}"}]

    def list_files(self, path, pattern="*"):
        if path in self.fail_list:
            raise OSError("Drive 503")
        return [{"name": p.rsplit("/", 1)[1], "path": p, "modified": "2026-04-01T00:00:00Z"}
                for p in self.files]

    def download_to_temp(self, path):
        if path in self.fail_download:
            raise OSError(f"download failed: {path}")
        f = self.tmp / path.replace("/", "_")
        f.write_bytes(self.files[path])
        return f


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.create_function("NOW", 0, lambda: "2026-11-10T00:00:00")
    conn.executescript(DDL)
    yield conn
    conn.close()


@pytest.fixture
def stub_extraction(fni, monkeypatch):
    """Replace the LLM: each file's bytes name the (num, amount) it 'reads'."""
    calls = []
    reads = {}

    def fake_extract(file_path, vendor, cost_types, config):
        calls.append(file_path)
        num, amount, ctype = reads[Path(file_path).read_bytes()]
        return {"amount_usd": amount, "invoice_num": num, "invoice_date": "2026-03-30",
                "cost_type": ctype, "confidence": 95}

    monkeypatch.setattr(fni, "_extract_with_llm", fake_extract)
    monkeypatch.setattr(fni, "_classify_keywords", lambda *a, **k: None)
    # No live Gemini: when the extraction names no cost type the scanner asks
    # the model, so a host with an API key classified "blank.pdf" and this
    # fixture passed only where no key existed.
    monkeypatch.setattr(fni, "_classify_llm", lambda *a, **k: ("Unknown", 0))
    monkeypatch.setattr(fni, "_pdf_text_fitz", lambda *a, **k: "")
    monkeypatch.setattr(fni, "_write_manual_amounts_template", lambda *a, **k: None)
    monkeypatch.setattr(fni, "_load_manual_amounts", lambda: {})
    return calls, reads


def scan(fni, db, store, health=None, **kw):
    return fni.scan_new_invoices(db, CONFIG, {}, store, since_year=2026, health=health, **kw)


# ── item 3: the same bill under two numbers ─────────────────────────────────

def test_gse_two_copies_two_numbers_is_one_row_and_one_issue(fni, db, tmp_path, stub_extraction):
    """The production BLE pair (#4778 / #500566, one $280 bill) was the SAME
    physical PDF at two Drive paths, so the two copies carry identical bytes.

    This test used to give the copies DIFFERENT bytes and pin "two numbers ->
    one row". That rule also swallowed genuinely separate bills (see the
    twelve-site test below); same content is what makes them one bill.
    """
    calls, reads = stub_extraction
    reads[b"ble-bill"] = ("4778", 280.00, "Repairs")
    store = FakeStore(tmp_path, {"Invoices/OM - Alpha - BLE/BLE 4778.pdf": b"ble-bill",
                                 "Invoices/OM - Alpha - BLE/BLE Receipt.pdf": b"ble-bill"})
    scan(fni, db, store)

    rows = db.execute("SELECT invoice_num, amount_usd FROM invoice_history").fetchall()
    assert len(rows) == 1, "the second copy must not become a second invoice"
    log = {r["file_key"]: r["outcome"] for r in db.execute("SELECT * FROM invoice_scan_log")}
    assert sorted(log.values()) == ["duplicate_file", "imported"]


def test_same_content_read_under_another_number_is_the_same_bill(fni, db):
    """The extractor is not deterministic: one PDF can read as two numbers.
    Same content hash as the file behind the stored row -> skip."""
    db.execute("INSERT INTO invoice_history (project_co, vendor_name, invoice_num, invoice_date, "
               "amount_usd, cost_type, source, pdf_path) VALUES "
               "('A','BLE','4778','2026-03-30',280,'Repairs','pdf_scan','p/a.pdf')")
    db.execute("INSERT INTO invoice_scan_log (file_key, content_sha256, outcome, invoice_id) "
               "VALUES ('p/a.pdf', 'abc', 'imported', 1)")
    dup = fni.probable_duplicate(db, "BLE", "A", "2026-03-30", 280.00)
    assert fni.duplicate_is_same_bill(db, dup, "500566", "abc") is True
    assert fni.duplicate_is_same_bill(db, dup, "500566", "other-hash") is False
    assert fni.duplicate_is_same_bill(db, dup, "4778", "other-hash") is True
    assert fni.duplicate_is_same_bill(db, dup, None, "other-hash") is True


def test_copy_without_an_invoice_number_is_one_row_and_one_issue(fni, db, tmp_path, stub_extraction):
    """Nothing tells the two apart -> the second is not imported, and says so."""
    calls, reads = stub_extraction
    reads[b"copy-a"] = ("4778", 280.00, "Repairs")
    reads[b"copy-b"] = (None, 280.00, "Repairs")
    store = FakeStore(tmp_path, {"Invoices/OM - Alpha - BLE/BLE 4778.pdf": b"copy-a",
                                 "Invoices/OM - Alpha - BLE/BLE Receipt.pdf": b"copy-b"})
    issues = scan(fni, db, store)

    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 1
    dup_issues = [i for i in issues if "probable_duplicate" in i["issue_types"]]
    assert len(dup_issues) == 1
    assert "not imported" in dup_issues[0]["action"]
    log = {r["file_key"]: r["outcome"] for r in db.execute("SELECT * FROM invoice_scan_log")}
    assert sorted(log.values()) == ["imported", "probable_duplicate"]
    queued = db.execute("SELECT issue_types, status FROM invoice_issues").fetchall()
    assert [(q["status"], "probable_duplicate" in q["issue_types"]) for q in queued] == [("open", True)]


def test_twelve_same_day_per_site_invoices_are_twelve_rows(fni, db, tmp_path, stub_extraction):
    """project_co is the LLC and one LLC has twelve sites: twelve $150 invoices
    on one date, each with its own number and its own PDF, are twelve bills.
    Vendor + LLC + date + amount used to import one and skip eleven."""
    calls, reads = stub_extraction
    files = {}
    for n in range(1, 13):
        body = f"site-{n}".encode()
        reads[body] = (f"INV-{1000 + n}", 150.00, "Vegetation")
        files[f"Invoices/OM - Alpha - BLE/site {n:02d}.pdf"] = body
    issues = scan(fni, db, FakeStore(tmp_path, files))

    nums = [r["invoice_num"] for r in db.execute("SELECT invoice_num FROM invoice_history")]
    assert sorted(nums) == sorted(f"INV-{1000 + n}" for n in range(1, 13))
    dup_issues = [i for i in issues if "probable_duplicate" in i["issue_types"]]
    assert len(dup_issues) == 11, "every look-alike after the first is still raised for review"
    assert all("imported" in i["action"] and "not imported" not in i["action"]
               for i in dup_issues)
    outcomes = [r["outcome"] for r in db.execute("SELECT outcome FROM invoice_scan_log")]
    assert outcomes == ["imported"] * 12
    assert db.execute("SELECT COUNT(*) FROM invoice_issues WHERE status='open'").fetchone()[0] == 11


def test_a_logged_file_is_never_extracted_again(fni, db, tmp_path, stub_extraction):
    """The conflicting copy's path was never recorded, so it was re-extracted weekly."""
    calls, reads = stub_extraction
    reads[b"copy-a"] = ("4778", 280.00, "Repairs")
    reads[b"copy-b"] = ("500566", 280.00, "Repairs")
    store = FakeStore(tmp_path, {"Invoices/OM - Alpha - BLE/a.pdf": b"copy-a",
                                 "Invoices/OM - Alpha - BLE/b.pdf": b"copy-b"})
    scan(fni, db, store)
    first = len(calls)
    assert first == 2
    scan(fni, db, store)
    scan(fni, db, store)
    assert len(calls) == first, "second and third weekly runs must not call the LLM"


def test_byte_identical_copy_is_not_re_extracted(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    reads[b"same-bytes"] = ("4778", 280.00, "Repairs")
    store = FakeStore(tmp_path, {"Invoices/OM - Alpha - BLE/a.pdf": b"same-bytes",
                                 "Invoices/OM - Alpha - BLE/copy of a.pdf": b"same-bytes"})
    scan(fni, db, store)
    assert len(calls) == 1
    outcomes = sorted(r["outcome"] for r in db.execute("SELECT outcome FROM invoice_scan_log"))
    assert outcomes == ["duplicate_file", "imported"]


def test_zero_amounts_are_never_probable_duplicates(fni, db):
    db.execute("INSERT INTO invoice_history (project_co, vendor_name, invoice_num, invoice_date, "
               "amount_usd, cost_type, source) VALUES ('A','BLE','1','2026-03-30',0,'Unknown','pdf_scan')")
    assert fni.probable_duplicate(db, "BLE", "A", "2026-03-30", 0.0) is None


def test_probable_duplicate_is_case_insensitive_on_vendor_and_exact_on_amount(fni, db):
    db.execute("INSERT INTO invoice_history (project_co, vendor_name, invoice_num, invoice_date, "
               "amount_usd, cost_type, source) VALUES ('A','BLE','4778','2026-03-30',280,'Repairs','pdf_scan')")
    assert fni.probable_duplicate(db, "ble", "A", "2026-03-30", 280.00)["invoice_num"] == "4778"
    assert fni.probable_duplicate(db, "BLE", "A", "2026-03-30", 280.50) is None
    assert fni.probable_duplicate(db, "BLE", "B", "2026-03-30", 280.00) is None


# ── item 5: first extraction is not final ───────────────────────────────────

def test_zero_amount_row_is_re_extracted_and_its_issue_resolved(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    path = "Invoices/OM - Alpha - BLE/scan.pdf"
    db.execute("INSERT INTO invoice_history (project_co, vendor_name, invoice_num, invoice_date, "
               "amount_usd, cost_type, source, pdf_path) VALUES "
               "('Alpha','BLE','7','2026-03-30',0,'Unknown','pdf_scan', ?)", (path,))
    db.execute("INSERT INTO invoice_issues (file_key, issue_types, status) VALUES (?, 'zero_amount', 'open')",
               (path,))
    reads[b"now-readable"] = ("7", 410.25, "Repairs")
    scan(fni, db, FakeStore(tmp_path, {path: b"now-readable"}))
    row = db.execute("SELECT amount_usd, cost_type FROM invoice_history").fetchone()
    assert (row["amount_usd"], row["cost_type"]) == (410.25, "Repairs")
    assert db.execute("SELECT status FROM invoice_issues").fetchone()["status"] == "resolved"
    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 1


def test_complete_row_is_not_re_extracted(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    path = "Invoices/OM - Alpha - BLE/ok.pdf"
    db.execute("INSERT INTO invoice_history (project_co, vendor_name, invoice_num, invoice_date, "
               "amount_usd, cost_type, source, pdf_path) VALUES "
               "('Alpha','BLE','8','2026-03-30',99,'Repairs','pdf_scan', ?)", (path,))
    scan(fni, db, FakeStore(tmp_path, {path: b"x"}))
    assert calls == []


def test_flagged_file_lands_in_the_issues_table(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    reads[b"unreadable"] = (None, 0.0, None)
    scan(fni, db, FakeStore(tmp_path, {"Invoices/OM - Alpha - BLE/blank.pdf": b"unreadable"}))
    row = db.execute("SELECT issue_types, status, filename FROM invoice_issues").fetchone()
    assert row["status"] == "open"
    assert "zero_amount" in row["issue_types"] and "unknown_cost_type" in row["issue_types"]
    assert row["filename"] == "blank.pdf"


# ── item 6: one Drive error costs one file, not the week ────────────────────

def test_one_download_failure_does_not_discard_the_other_imports(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    reads[b"good-1"] = ("1", 100.00, "Repairs")
    reads[b"good-2"] = ("3", 300.00, "Repairs")
    files = {"Invoices/OM - Alpha - BLE/a.pdf": b"good-1",
             "Invoices/OM - Alpha - BLE/b.pdf": b"never-read",
             "Invoices/OM - Alpha - BLE/c.pdf": b"good-2"}
    store = FakeStore(tmp_path, files)
    store.fail_download.add("Invoices/OM - Alpha - BLE/b.pdf")
    health = RunHealth("t")
    scan(fni, db, store, health=health)
    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 2
    assert health.failed == 1 and health.exit_code() == 2
    assert "b.pdf" in health.reasons[0]


def test_unlistable_folder_is_recorded_and_the_next_folder_still_runs(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    reads[b"ok"] = ("5", 50.00, "Repairs")

    class TwoFolders(FakeStore):
        def list_folders(self, path):
            return [{"name": "OM - Alpha - Broken", "path": "Invoices/OM - Alpha - Broken"},
                    {"name": "OM - Alpha - BLE", "path": "Invoices/OM - Alpha - BLE"}]

    store = TwoFolders(tmp_path, {"Invoices/OM - Alpha - BLE/ok.pdf": b"ok"})
    store.fail_list.add("Invoices/OM - Alpha - Broken")
    health = RunHealth("t")
    scan(fni, db, store, health=health)
    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 1
    assert health.exit_code() == 2
    assert any("Broken" in r for r in health.reasons)


def test_missing_invoices_folder_is_degraded_not_clean(fni, db, tmp_path):
    class NoFolder(FakeStore):
        def exists(self, path):
            return False
    health = RunHealth("t")
    assert scan(fni, db, NoFolder(tmp_path, {}), health=health) == []
    assert health.exit_code() == 2


def test_dry_run_writes_nothing(fni, db, tmp_path, stub_extraction):
    calls, reads = stub_extraction
    reads[b"a"] = ("1", 10.00, "Repairs")
    scan(fni, db, FakeStore(tmp_path, {"Invoices/OM - Alpha - BLE/a.pdf": b"a"}), dry_run=True)
    for table in ("invoice_history", "invoice_scan_log", "invoice_issues"):
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


# ── folder project name -> LLC ─────────────────────────────────────────────

ALIASES = {
    "Maplewood Solar LLC": "Maplewood Solar LLC",
    "MW 2": "Maplewood Solar LLC",
    "Pine Hollow": "Pine Hollow Solar LLC",
    "Pine Hollow Grange": "Pine Hollow Water Solar LLC",
    "Fairhaven Solar": "Fairhaven SD Solar LLC",
}


@pytest.mark.parametrize("folder_project, llc", [
    ("MW2 DG", "Maplewood Solar LLC"),          # spacing inside the alias differs
    ("MW 2", "Maplewood Solar LLC"),
    ("mw-2", "Maplewood Solar LLC"),
    ("Pine Hollow Grange", "Pine Hollow Water Solar LLC"),   # longest alias wins
    ("Pine Hollow", "Pine Hollow Solar LLC"),
    ("Fairhaven Solar", "Fairhaven SD Solar LLC"),
])
def test_folder_project_resolves_by_words(fni, folder_project, llc):
    assert fni.resolve_project_co(folder_project, ALIASES) == llc


def test_an_unknown_folder_project_is_reported_not_guessed(fni):
    assert fni.resolve_project_co("Fairhaven Annex", ALIASES) is None
    assert fni.resolve_project_co("MW3 DG", ALIASES) is None
