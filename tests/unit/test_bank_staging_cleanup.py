"""A dry run must not delete a statement, and two runs must not share staging.

``main()`` deleted ``STAGING_DIR/*.pdf`` *before* it even looked at ``--dry-run``
(the cleanup sat above the dry-run branch), so a preview could destroy a
manually downloaded or unfiled statement. It also had no lock, so two
overlapping runs deleted and renamed each other's files.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "download-statements.py"


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    """The script, executed against the tracked sanitized bank-config example
    (tests/unit/conftest.py) — never the gitignored tenant file."""
    return download_statements_loader("_download_statements_staging")


def _pdfs(staging: Path) -> list[Path]:
    return sorted(staging.glob("*.pdf"))


def test_a_dry_run_leaves_existing_pdfs_in_place(ds, tmp_path, capsys):
    (tmp_path / "manual.pdf").write_bytes(b"%PDF")
    ds._prepare_staging(tmp_path, dry_run=True)
    assert [p.name for p in _pdfs(tmp_path)] == ["manual.pdf"]
    assert "left in place (dry run)" in capsys.readouterr().out


def test_a_real_run_moves_pdfs_aside_instead_of_deleting_them(ds, tmp_path, capsys):
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(b"%PDF")
    ds._prepare_staging(tmp_path, dry_run=False)
    assert _pdfs(tmp_path) == [], "staging/*.pdf must be empty for rename-statements.py"
    moved = sorted(p.name for p in (tmp_path / "_previous").rglob("*.pdf"))
    assert moved == ["a.pdf", "b.pdf"]
    assert "Moved 2 old file(s)" in capsys.readouterr().out


def test_a_fresh_lock_refuses_an_overlapping_run(ds, tmp_path, capsys):
    lock = tmp_path / ".download.lock"
    lock.write_text("pid=123 started=2026-10-19T09:00:00\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        ds._acquire_lock(tmp_path)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "Another download run holds" in out
    assert "refusing to start" in out


def test_a_lock_older_than_six_hours_is_replaced(ds, tmp_path, capsys):
    lock = tmp_path / ".download.lock"
    lock.write_text("pid=123 started=old\n", encoding="utf-8")
    old = time.time() - 7 * 3600
    os.utime(lock, (old, old))

    got = ds._acquire_lock(tmp_path)
    assert got == lock
    assert "pid=" in lock.read_text(encoding="utf-8")
    assert "replacing it" in capsys.readouterr().out

    ds._release_lock(lock)
    assert not lock.exists()


def test_a_failure_before_the_browser_block_still_releases_the_lock(ds, monkeypatch, tmp_path):
    """The acquire→cleanup→header span used to sit outside the try/finally, so a
    failure there left the lock behind and refused the next run for six hours."""
    monkeypatch.setattr(ds, "STAGING_DIR", tmp_path)
    monkeypatch.setattr(ds.sys, "argv", ["download-statements.py", "--dry-run"])

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(ds, "_prepare_staging", _boom)

    with pytest.raises(RuntimeError, match="boom"):
        ds.main()
    assert not (tmp_path / ".download.lock").exists(), \
        "the lock must not survive a pre-browser failure"


def test_a_refused_overlap_does_not_unlink_the_other_runs_lock(ds, monkeypatch, tmp_path):
    """Acquiring inside the try means SystemExit also hits the finally; releasing
    must be a no-op when this run never took a lock."""
    lock = tmp_path / ".download.lock"
    lock.write_text("pid=other started=now\n", encoding="utf-8")
    monkeypatch.setattr(ds, "STAGING_DIR", tmp_path)
    monkeypatch.setattr(ds.sys, "argv", ["download-statements.py", "--dry-run"])

    with pytest.raises(SystemExit) as exc:
        ds.main()

    assert exc.value.code == 1
    assert lock.exists(), "releasing must not remove a lock this run never took"
    assert "pid=other" in lock.read_text(encoding="utf-8")
