"""Bank statements are filed as ``<Bank>_BankStatement_…``, never ``PaymentInvoice``.

Until 2026-10-21 the renamer stamped every statement with ``PaymentInvoice`` —
a token borrowed from the file-renamer's vendor document types — so 567 filed
bank statements read as invoices. All three name producers now share one
constant, and a copy still carrying the legacy label counts as "already
filed" for the dedupe (so a stray un-relabelled file does not get a second copy).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "bank-downloader" / "scripts"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_label_is_bank_statement():
    ren = _load("_rename_statements_label", "rename-statements.py")
    assert ren.STATEMENT_LABEL == "BankStatement"
    assert ren.LEGACY_STATEMENT_LABEL == "PaymentInvoice"


def test_no_name_producer_hardcodes_the_old_token():
    for f in ("rename-statements.py", "ocr-statement-names.py", "migrate-statement-names.py"):
        src = (SCRIPTS / f).read_text(encoding="utf-8")
        assert "_PaymentInvoice_" not in src, f"{f} still builds a PaymentInvoice name"
        # the f-string that builds the canonical name must go through the constant
        assert "STATEMENT_LABEL}_{entity}" in src, f"{f} does not use STATEMENT_LABEL"


def test_dedupe_recognises_a_legacy_labelled_copy():
    src = (SCRIPTS / "rename-statements.py").read_text(encoding="utf-8")
    assert "LEGACY_STATEMENT_LABEL" in src
    assert 'legacy_rel if _drive_call("exists", store.exists, legacy_rel)' in src
