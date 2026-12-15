"""Billing parties come from config and the renamer can extend them.

`BILLING_PARTIES` was a hardcoded dict in rename-workflow.py — the same defect
as `ENTITIES`, which the 2026-07-28 open-source scrub turned into placeholders
that matched nothing. This table escaped the scrub by luck, so it kept working
and nobody looked at it.

It also could not grow: an unrecognised biller fell through to the Gemini vision
fallback, which answers and then forgets, so every later document from that
vendor paid for another call and could come back spelled differently. Learning
the name once is the bargain `qbo_class_aliases` already strikes.

Expectations are DERIVED from the resolver, so this file is valid against both
a real tenant and the sanitized template.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

from core import billing_parties
from core.config_loader import config_path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules/file-renamer/rename-workflow.py"


@pytest.fixture(scope="module")
def rw():
    spec = importlib.util.spec_from_file_location("rename_workflow", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _code_only(path: Path) -> str:
    """Source with comments and strings stripped — this file and the renamer
    both discuss the old table in prose."""
    import io
    import tokenize
    out = []
    with open(path, "rb") as fh:
        for tok in tokenize.tokenize(io.BytesIO(fh.read()).readline):
            if tok.type not in (tokenize.COMMENT, tokenize.STRING):
                out.append(tok.string)
    return " ".join(out)


def test_the_literal_table_is_gone():
    code = _code_only(SCRIPT)
    assert "BILLING_PARTIES = {" not in code.replace(" ", ""), \
        "BILLING_PARTIES is still a literal dict in the renamer"
    assert "billing_parties.load" in code.replace(" ", ""), \
        "the renamer does not load billing parties from config"


def test_table_is_populated_and_uppercase(rw):
    assert rw.BILLING_PARTIES, "no billing parties resolved from config"
    for token, pats in rw.BILLING_PARTIES.items():
        assert token and token == re.sub(r"[^A-Za-z0-9_]", "", token), token
        for p in pats:
            assert p == p.upper(), f"{token}: {p!r} is not uppercase"
            assert len(p) >= billing_parties.MIN_PATTERN_LEN


def test_patterns_are_longest_first(rw):
    """detect_billing_party returns the FIRST pattern that appears, so a short
    alias ahead of a longer one decides the match."""
    for token, pats in rw.BILLING_PARTIES.items():
        assert pats == sorted(pats, key=len, reverse=True), token


def test_every_configured_biller_is_detected(rw):
    """The end-to-end property: a document naming the biller resolves to its
    token. Derived from whatever config supplies."""
    for token, pats in rw.BILLING_PARTIES.items():
        for p in pats:
            got = rw.detect_billing_party(f"STATEMENT FROM {p} PO BOX 1")
            assert got in rw.BILLING_PARTIES, f"{p!r} -> {got!r}"


def test_tracked_template_carries_no_real_billers():
    """The tracked copy is a placeholder. Real vendor lists are business data
    and belong in config/local/, same rule as entities.json."""
    tracked = ROOT / "config" / "billing-parties.json"
    assert tracked.exists(), "config/billing-parties.json template is missing"
    data = json.loads(tracked.read_text(encoding="utf-8"))
    keys = [k for k in data if not k.startswith("_")]
    assert keys, "template has no example entries"
    for k in keys:
        assert "CHANGE_ME" in k, f"tracked template names a real biller: {k}"


def test_learn_records_an_unknown_biller(tmp_path, monkeypatch):
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    store = {}
    monkeypatch.setattr(billing_parties, "_load_learned", lambda: store)
    monkeypatch.setattr(billing_parties, "_save_learned",
                        lambda t: store.update(t))
    token = billing_parties.learn("Panel Polishers LLC", {})
    assert token == "PanelPolishersLLC"
    assert store[token] == ["PANEL POLISHERS LLC"]


def test_learn_refuses_noise(monkeypatch):
    """A two-character 'biller' would fire inside unrelated text forever."""
    monkeypatch.setattr(billing_parties, "_save_learned",
                        lambda t: pytest.fail("must not persist noise"))
    assert billing_parties.learn("", {}) == ""
    assert billing_parties.learn("AB", {}) == ""


def test_learn_is_idempotent_and_defers_to_the_seed(monkeypatch):
    """Never re-record something already reachable, under any token — that is
    what would let the store grow without bound across runs."""
    monkeypatch.setattr(billing_parties, "_save_learned",
                        lambda t: pytest.fail("must not persist a known biller"))
    seed = {"ExampleLeasing": ["EXAMPLE LEASING", "EQUIPMENT FINANCE"]}
    assert billing_parties.learn("Example Leasing", seed) == "ExampleLeasing"
    assert billing_parties.learn("Equipment Finance", seed) == ""


def test_seed_wins_a_token_collision(monkeypatch):
    """A human's spelling of a biller outranks a model's."""
    monkeypatch.setattr(billing_parties, "get_config",
                        lambda n: {"NBKC": ["NBKC BANK"]} if n == "billing-parties" else {})
    monkeypatch.setattr(billing_parties, "_load_learned",
                        lambda: {"NBKC": ["NBKC BANK", "NBKC N.A."]})
    table = billing_parties.load()
    assert "NBKC BANK" in table["NBKC"] and "NBKC N.A." in table["NBKC"]


def test_cloud_run_persists_to_gcs_not_the_container_filesystem(monkeypatch):
    """The write-back gate.

    config_loader.save_config() writes to config/local/, which dies with the
    Cloud Run execution — the learned biller would be re-learned, and
    re-charged to Gemini, on every run while appearing to work. Same shape as
    the rotated monitoring tokens that were lost on every container restart
    until 2026-08-17.
    """
    monkeypatch.setenv("GCS_BUCKET", "some-bucket")
    monkeypatch.setattr(billing_parties, "save_config",
                        lambda *a, **k: pytest.fail(
                            "learned biller written to the ephemeral container FS"))
    uploaded = {}

    class _Blob:
        def exists(self): return False
        def upload_from_string(self, data, content_type=None):
            uploaded["data"] = data

    class _Bucket:
        def blob(self, name):
            uploaded["name"] = name
            return _Blob()

    class _Client:
        def bucket(self, name): return _Bucket()

    import sys
    import types
    fake = types.ModuleType("google.cloud.storage")
    fake.Client = _Client
    monkeypatch.setitem(sys.modules, "google.cloud.storage", fake)

    billing_parties.learn("Brand New Vendor Inc", {})
    assert uploaded.get("name") == billing_parties.GCS_OBJECT
    assert "BRAND NEW VENDOR INC" in uploaded.get("data", "")


def test_learned_store_path_is_gitignored():
    """It holds tenant vendor names and is machine-written."""
    p = config_path(f"{billing_parties.LEARNED_CONFIG}.json")
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "config/local" in gitignore
    assert "local" in p.parts or not p.exists(), \
        f"learned store resolves outside config/local/: {p}"


# ── the OCR-damaged account label ────────────────────────────────────────────

def test_account_survives_a_garbled_label(rw):
    """These arrive as scanned images and Tesseract garbles the tail of the
    label. One August 2026 lease invoice reads "LOAN NUMEER: 60021"
    (B misread as E), so matching the literal word NUMBER found nothing and the
    file was named `_NA_` while every other month in the archive carries the
    account. The anchor is "LOAN NUM…" followed by digits."""
    assert rw.detect_account("SOLAR LEASE INVOICE LOAN NUMEER: 60021 PAGE 1") == "60021"
    assert rw.detect_account("LOAN NUMBER: 60021") == "60021"
    assert rw.detect_account("LOAN NUMBHER 60021") == "60021"


def test_account_label_is_still_anchored(rw):
    """The loosened tail must not make the label match anything."""
    assert rw.detect_account("LOAN AMOUNT 60021") == "NA"
    assert rw.detect_account("NUMBER OF PANELS 60021") == "NA"


def test_biller_matching_is_boundary_aware_and_ocr_tolerant(rw, monkeypatch):
    """Billers used a bare `p in text` while entities had already moved to the
    boundary-aware matcher — the same gap that made an OCR'd lease invoice
    lose its account number. The billers here are synthetic: the rule is under
    test, not a tenant's list."""
    monkeypatch.setattr(rw, "BILLING_PARTIES",
                        {"KeystoneElectric": ["KEYSTONE ELECTRIC"], "NBKC": ["NBKC"]})
    assert rw.detect_billing_party("REMIT TO KEYSTONE  ELECTRIC PO BOX 1") == \
        rw.detect_billing_party("REMIT TO KEYSTONE ELECTRIC PO BOX 1") == "KeystoneElectric"
    assert rw.detect_billing_party("REMIT TO KEYSTONE\nELECTRIC PO BOX 1") == "KeystoneElectric"
    # a short token must not fire inside a longer word
    assert rw.detect_billing_party("PRENBKCITY HOLDINGS") == "Unknown"


def test_longest_biller_pattern_wins(rw):
    """Config order must not decide the match. Previously first-key-wins meant
    a short alias listed early could claim a longer, more specific name."""
    table = {"Short": ["ACME BANK"], "Long": ["ACME BANK OF CENTRAL VALLEY"]}
    assert rw._best_match("PAID TO ACME BANK OF CENTRAL VALLEY", table) == "Long"
    assert rw._best_match("PAID TO ACME BANK", table) == "Short"


def test_prompt_names_no_sanitized_placeholder(rw):
    """The scrub's placeholder survived inside the Gemini PROMPT.

    It read "Otherwise 'YourCompany'", so when the model could not match an
    entity it returned that literal and the renamer filed
    `PanelPolishers_PaymentInvoice_YourCompany_NA_August_2026.pdf` in
    production. Exactly the ENTITIES defect, hiding in a string the table scan
    never looked at.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    prompt = src[src.index("def _gemini_extract_fields"):]
    prompt = prompt[:prompt.index("\ndef ", 10)]
    for bad in ("YourCompany", "Your Company", "CHANGE_ME", "ENTITY1"):
        assert bad not in prompt, f"prompt still names the placeholder {bad!r}"
    assert "PARENT_ENTITY" in prompt, \
        "prompt does not derive the parent-company fallback from config"


def test_prompt_asks_for_a_matchable_biller_spelling(rw):
    """It asked for "PascalCase, no spaces", so learned patterns came back as
    PANELPOLISHERS — a string that can never appear on a page reading "Solar
    Polishers", so the biller would be re-learned on every run forever."""
    # The prompt is tracked config since 2026-11-12, not Python source.
    from core.prompts import load
    prompt = load("renamer_label_system").body
    biller = prompt[prompt.index("billing_party: the company"):prompt.index("- doc_type")]
    assert "no spaces" not in biller, biller
    assert "AS " in biller and "PRINTED" in biller, biller


def test_run_together_names_are_split_before_storing():
    from core.billing_parties import split_runtogether as f
    assert f("PanelPolishers") == "Panel Polishers"
    assert f("CedarCountyTaxCollector") == "Cedar County Tax Collector"
    assert f("Cedar County Tax Collector") == "Cedar County Tax Collector"
    assert f("NBKC") == "NBKC"          # an acronym must survive intact


def test_learned_pattern_matches_real_document_text(rw, monkeypatch):
    """The property that makes learning worth anything: the stored pattern must
    match the words as they appear on the NEXT document."""
    store = {}
    monkeypatch.setattr(billing_parties, "_load_learned", lambda: store)
    monkeypatch.setattr(billing_parties, "_save_learned", lambda t: store.update(t))
    billing_parties.learn("PanelPolishers", {})       # a run-together answer
    table = {k: v for k, v in store.items()}
    assert rw._best_match("INVOICE FROM PANEL POLISHERS LLC", table) == "PanelPolishers"


def test_invoice_number_is_a_last_resort_account(rw):
    """A vendor bill has no account, only its own number — but a lease
    statement carries both, and there the ACCOUNT is what identifies the
    relationship."""
    assert rw.detect_account("PANEL POLISHERS INVOICE 1103 TOTAL DUE") == "1103"
    both = "INVOICE NUMBER 2100777 ACCOUNT NUMBER 5550012345 DUE 09/01/2026"
    assert rw.detect_account(both) == "5550012345"


def test_client_number_outranks_matter_and_invoice_numbers(rw):
    """A professional-services statement carries several numbers and only one
    of them identifies the relationship.

    The Harlow Reed statement shows "Client No. 400123, Matter No. 0500789,
    Invoice No. 2300456" and, in its remittance block, the FIRM'S OWN bank
    "Account #: 010100055512". A last-resort invoice pattern alone picked a
    matter number.
    """
    txt = ("HARLOW REED LLP STATEMENT OF ACCOUNT CLIENT NO. 400123 "
           "MATTER NO. 0500789 INVOICE NO. MATTER NO. DATE 2300456 0500789 "
           "ACCOUNT NAME: HARLOW REED ACCOUNT #: 010100055512")
    assert rw.detect_account(txt) == "400123"


# ── the period is the DOCUMENT's date ────────────────────────────────────────

def test_plain_vendor_invoice_classifies_without_the_model(rw):
    """A vendor invoice matched none of the PaymentInvoice keywords, so it came
    out Unknown -- which set hard_doc and handed the PERIOD to the vision
    fallback. A Panel Polishers bill dated 08/29/2026 says "cleaning done on
    July 29" in its description, so the model answered July and overwrote a
    date the regexes had already read correctly."""
    txt = ("PANEL POLISHERS BILL TO ACME HOLDINGS INVOICE NO.: 1103 TERMS: NET 30 "
           "INVOICE DATE: 08/29/2026 DUE DATE: 09/28/2026 SOLAR PANEL CLEANING "
           "CLEANING DONE ON JULY 29")
    assert rw.detect_type(txt) == "PaymentInvoice"
    assert rw.detect_month_year(txt, "PaymentInvoice") == ("August", "2026")


def test_lease_statement_is_still_a_lease_invoice(rw):
    """LeaseInvoice is checked first, so adding invoice keywords to
    PaymentInvoice must not reclassify a lease statement -- which also prints
    "Invoice Number"."""
    txt = ("EXAMPLE LEASING ACCOUNT SUMMARY INVOICE NUMBER 2100777 ACCOUNT NUMBER 5550012345 "
           "DUE DATE 09/01/2026 STATEMENT DATE 08/12/2026 LEASE BILLING DUE")
    assert rw.detect_type(txt) == "LeaseInvoice"
    assert rw.detect_month_year(txt, "LeaseInvoice") == ("August", "2026")


def test_due_date_is_never_the_period(rw):
    """The generic DATE pattern matches the "DATE:" inside "DUE DATE:". The
    convention is the document's own date: a lease statement dated 02/09/2026
    with a 03/01/2026 due date is filed February."""
    # The property that matters: whenever the document states its own date,
    # that wins — in either order on the page.
    assert rw.detect_month_year("INVOICE DATE: 08/29/2026 DUE DATE: 09/28/2026",
                                "PaymentInvoice") == ("August", "2026")
    assert rw.detect_month_year("DUE DATE: 09/28/2026 INVOICE DATE: 08/29/2026",
                                "PaymentInvoice") == ("August", "2026")
    assert rw.detect_month_year("DUE DATE 09/01/2026 STATEMENT DATE 08/12/2026",
                                "LeaseInvoice") == ("August", "2026")
    # A document that states ONLY a due date still falls through to the generic
    # last-resort date pattern. That is deliberate — a date is more useful than
    # "Unknown" — but it is a fallback, not the convention.


def test_prompt_says_which_date_it_wants(rw):
    from core.prompts import load
    prompt = load("renamer_label_system").body
    assert "NOT the due date" in prompt and "performed" in prompt, \
        "prompt does not distinguish the document date from the service period"


def test_importing_the_renamer_changes_no_environment_variable():
    """Importing the renamer must not load .env.local into os.environ.

    It did, at module level: every secret in the file and DEPLOY_PROFILE=cloud
    leaked into every later test of a whole-suite run, and the scheduler test
    then registered zero jobs (2026-11-30). The load belongs to `__main__`.
    """
    import os

    before = dict(os.environ)
    spec = importlib.util.spec_from_file_location("rename_workflow_envcheck", SCRIPT)
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
    after = dict(os.environ)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, f"importing rename-workflow.py changed: {changed}"


def test_env_local_is_loaded_only_under_main():
    """Structural half of the check above, valid on a clean clone with no
    .env.local and whatever earlier tests left in os.environ: no call to an
    env loader outside the `if __name__ == "__main__":` block."""
    import ast

    tree = ast.parse(SCRIPT.read_text())
    loaders = {"load_dotenv", "_load_dotenv", "apply_env_local"}

    def is_main_guard(node):
        return (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == "__name__")

    offenders = []
    for top in tree.body:
        if is_main_guard(top):
            continue
        for n in ast.walk(top):
            if isinstance(n, ast.Call):
                f = n.func
                name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
                if name in loaders:
                    offenders.append(n.lineno)
    assert not offenders, f"env loader called outside __main__ at lines {offenders}"
