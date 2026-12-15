"""P1 — `--reparse-invoice N` is a SCOPED run, not a full pipeline.

F5: `only_flags` listed only the four `--*-only` flags, so `--reparse-invoice N`
on its own left `run_all` True — Step 1 fetched mail, Step 4 filed approved
invoices, and the daily summary email went out, all on top of parsing the one
row. The Run modal exposes `--reparse-invoice`, so an operator using it
triggered a full run without meaning to.

This drives `main()` and asserts which steps were actually called, rather than
reading `only_flags` back (a constant that would agree with itself).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"


@pytest.fixture(scope="module")
def wrapper():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "run_ap_checker_reparse_under_test", SCRIPTS / "run-ap-checker.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(SCRIPTS))


class _Spy:
    def __init__(self):
        self.calls = {}

    def hit(self, name):
        self.calls[name] = self.calls.get(name, 0) + 1
        return 0

    def count(self, name):
        return self.calls.get(name, 0)


@pytest.fixture()
def wired(wrapper, monkeypatch, tmp_path):
    """Wire main()'s collaborators to spies; return (run, spy, parse_ids).

    The step functions are imported INSIDE main() (`from step1_fetch import
    fetch_invoices`), so they are patched on their source modules, not on the
    orchestrator.
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import step1_fetch
    import step2_parse
    import step4_file

    spy = _Spy()
    parse_ids = {"v": None}

    cfg = tmp_path / "ap-config.json"
    cfg.write_text(json.dumps({
        "mode": "production",
        "paths": {"inbox_folder": "Invoices/Inbox", "review_folder": "_Review"},
        "notifications": {"send_daily_summary": True},
    }))

    monkeypatch.setattr(step1_fetch, "fetch_invoices", lambda *a, **k: spy.hit("fetch"))
    monkeypatch.setattr(step1_fetch, "refetch_missing", lambda *a, **k: spy.hit("refetch"))
    monkeypatch.setattr(step2_parse, "parse_invoices",
                        lambda *a, **k: (parse_ids.__setitem__("v", k.get("invoice_id")),
                                         spy.hit("parse"))[1])
    monkeypatch.setattr(step4_file, "check_closeout", lambda *a, **k: spy.hit("closeout"))
    monkeypatch.setattr(wrapper, "setup_logging",
                        lambda config: (logging.getLogger("reparse-test"), None))
    monkeypatch.setattr(wrapper, "get_or_default_store", lambda store=None: object())
    monkeypatch.setattr(wrapper, "send_summary_email", lambda *a, **k: spy.hit("email"))

    def run(*argv):
        monkeypatch.setattr(sys, "argv",
                            ["run-ap-checker.py", "--config", str(cfg), *argv])
        return wrapper.main()

    return run, spy, parse_ids


def test_reparse_alone_parses_only_that_invoice(wired):
    run, spy, parse_ids = wired
    run("--reparse-invoice", "231")
    assert parse_ids["v"] == 231, "Step 2 must receive the id it was asked for"
    assert spy.count("parse") == 1
    assert spy.count("fetch") == 0, "a re-parse must not fetch mail (F5)"
    assert spy.count("closeout") == 0, "a re-parse must not file approved invoices"
    assert spy.count("email") == 0, "a re-parse must not send the daily summary"


def test_parse_only_stays_scoped(wired):
    run, spy, _ = wired
    run("--parse-only")
    assert spy.count("parse") == 1
    assert spy.count("fetch") == 0 and spy.count("closeout") == 0 and spy.count("email") == 0


def test_a_bare_run_is_still_the_full_pipeline(wired):
    """The control: P1 must not make the ordinary run stop doing its job."""
    run, spy, _ = wired
    run()
    assert spy.count("fetch") == 1
    assert spy.count("parse") == 1
    assert spy.count("closeout") == 1
    assert spy.count("email") == 1
