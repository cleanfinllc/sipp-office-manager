"""Unit tests for scheduler.validate_installation() startup guard.

Verifies the guard exits cleanly when essential files are missing (stale path)
and passes when the repo is complete.
"""
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def test_validate_installation_passes_when_complete():
    """Guard passes when office_manager.py, config/office-config.json, core/ exist."""
    from scheduler import validate_installation
    # Should not raise / exit
    validate_installation()


def test_validate_installation_exits_when_files_missing():
    """Guard calls sys.exit(1) when essential files are missing."""
    import scheduler as sched_mod

    # Simulate a stale ROOT by monkeypatching the ROOT constant
    fake_root = Path("/tmp/sipp-nonexistent-stale-path-12345")
    with mock.patch.object(sched_mod, "ROOT", fake_root):
        with pytest.raises(SystemExit) as exc_info:
            sched_mod.validate_installation()
        assert exc_info.value.code == 1