"""rename-statements.py: a transient Drive error is retried, and one file's
failure never aborts the batch.

2026-10-21: Google Drive answered ``HttpError 500 "Internal Error"`` to a
plain files.list inside ``store.exists()`` on the fifth of nine NBKC
statements; the exception escaped ``process_pdf`` and the remaining four
stayed in staging unfiled while Step 2 reported exit 1.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "rename-statements.py"


@pytest.fixture(scope="module")
def rn():
    from core import config_loader
    real = config_loader.module_config_path

    def _redirect(module, filename):
        if (module, filename) == ("bank-downloader", "bank-config.json"):
            return ROOT / "modules" / "bank-downloader" / "bank-config.example.json"
        return real(module, filename)
    config_loader.module_config_path = _redirect
    try:
        for p in (str(ROOT), str(SCRIPT.parent)):
            if p not in sys.path:
                sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location("_rename_statements_resilience", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        yield mod
    finally:
        config_loader.module_config_path = real


@pytest.fixture(autouse=True)
def _no_sleep(rn, monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)


def test_transient_error_is_retried_then_succeeds(rn, capsys):
    calls = []

    def flaky(path):
        calls.append(path)
        if len(calls) < 3:
            raise RuntimeError('<HttpError 500 ... "Internal Error">')
        return False

    assert rn._drive_call("exists", flaky, "a/b.pdf") is False
    assert len(calls) == 3
    assert "retry 2/3" in capsys.readouterr().out


def test_persistent_error_raises_after_the_retries(rn):
    def dead(path):
        raise RuntimeError("Internal Error")
    with pytest.raises(RuntimeError, match="failed after 3 attempts"):
        rn._drive_call("exists", dead, "a/b.pdf")


def test_every_store_call_in_process_pdf_goes_through_the_retry():
    src = SCRIPT.read_text(encoding="utf-8")
    body = src[src.index("def process_pdf"):src.index("def main")]
    assert "store.exists(" not in body.replace("_drive_call(\"exists\", store.exists,", "")
    assert '_drive_call("exists", store.exists, dest_rel)' in body
    assert '_drive_call("exists", store.exists, legacy_rel)' in body
    assert '_drive_call("download", store.download_to_temp, existing_rel)' in body
    assert '_drive_call("upload", store.write_bytes, dest_rel' in body


def test_one_failing_file_does_not_abort_the_batch(rn, tmp_path, monkeypatch, capsys):
    for n in ("a.pdf", "b.pdf", "c.pdf"):
        (tmp_path / n).write_bytes(b"%PDF-1.4 x")
    seen = []

    def fake_process(pdf, dry_run=False):
        seen.append(pdf.name)
        if pdf.name == "b.pdf":
            raise RuntimeError("Drive exists failed after 3 attempts: Internal Error")
        return True

    monkeypatch.setattr(rn, "process_pdf", fake_process)
    monkeypatch.setattr(sys, "argv", ["rename-statements.py", "--staging", str(tmp_path)])
    rc = rn.main()
    assert seen == ["a.pdf", "b.pdf", "c.pdf"], "the batch must continue past the failure"
    out = capsys.readouterr().out
    assert "ERROR — left in staging" in out and "Renamed & moved : 2" in out
    assert "Errors           : 1" in out
    assert rc == 1, "a file left behind by an error is a non-zero exit"


def test_clean_batch_exits_zero(rn, tmp_path, monkeypatch):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4 x")
    monkeypatch.setattr(rn, "process_pdf", lambda pdf, dry_run=False: True)
    monkeypatch.setattr(sys, "argv", ["rename-statements.py", "--staging", str(tmp_path)])
    assert rn.main() == 0


def test_main_propagates_its_exit_code():
    src = SCRIPT.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":\n    sys.exit(main())' in src
