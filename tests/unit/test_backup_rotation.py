"""Backup rotation keeps the newest sets BY NAME, never by mtime.

On 2026-11-18 the August backup sets' mtimes were rewritten (a Syncthing
resync or copy), and the `ls -t` rotation then pruned thirteen November sets
while keeping nine from August. These tests drive the real shell helper.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "backup-sets.sh"
SCRIPTS = [ROOT / "scripts" / "cloud-backup.sh", ROOT / "scripts" / "local-backup.sh"]

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")


def _bash(script: str) -> str:
    return subprocess.run(["bash", "-c", f'. "{HELPER}"; {script}'],
                          check=True, capture_output=True, text=True).stdout


def _make_sets(tmp_path: Path) -> list[str]:
    old = [f"2026-08-{d:02d}_123013" for d in (14, 15, 20, 21, 23, 24)]
    new = [f"2026-11-{d:02d}_123018" for d in range(2, 18)] + ["2026-12-02_123003"]
    for name in old + new:
        (tmp_path / name).mkdir()
    # The incident: the OLD sets carry the newest mtimes.
    for i, name in enumerate(new):
        os.utime(tmp_path / name, (1_000_000 + i, 1_000_000 + i))
    for i, name in enumerate(old):
        os.utime(tmp_path / name, (2_000_000 + i, 2_000_000 + i))
    (tmp_path / "cloud").mkdir()
    (tmp_path / "cloud-final-preteardown-2026-08-14_133747").mkdir()
    os.utime(tmp_path / "cloud", (3_000_000, 3_000_000))
    return sorted(old + new, reverse=True)


def test_newest_set_is_judged_by_name_not_mtime(tmp_path):
    expected = _make_sets(tmp_path)
    assert _bash(f'newest_backup_set "{tmp_path}"').strip() == expected[0] == "2026-12-02_123003"


def test_prune_keeps_the_newest_names_and_never_touches_archives(tmp_path):
    expected = _make_sets(tmp_path)
    _bash(f'prune_backup_sets "{tmp_path}" 14')
    left = sorted(p.name for p in tmp_path.iterdir())
    assert sorted(expected[:14]) + ["cloud", "cloud-final-preteardown-2026-08-14_133747"] == sorted(left)
    assert not any(n.startswith("2026-08-") and n[10] == "_" for n in left), left


def test_prune_with_fewer_sets_than_keep_removes_nothing(tmp_path):
    (tmp_path / "2026-12-01_123003").mkdir()
    assert _bash(f'prune_backup_sets "{tmp_path}" 14') == ""
    assert (tmp_path / "2026-12-01_123003").is_dir()


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_backup_scripts_use_the_helper_and_never_sort_by_mtime(script):
    text = script.read_text()
    assert re.search(r"\bls\b[^\n|]*-[a-zA-Z]*t", text) is None, f"{script.name} sorts by mtime"
    assert "backup-sets.sh" in text and "prune_backup_sets" in text and "newest_backup_set" in text
    # A set that already existed is not proof this run produced one.
    assert '"$NEWEST_NAME" = "$BEFORE"' in text
