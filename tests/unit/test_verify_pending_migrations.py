"""A table a PENDING migration creates is not drift.

Found 2026-11-09 deploying migration 0025 (incident_evidence): om_db was
correctly stamped 0024, the new table was declared in the schema file and
created by 0025, and `verify_migration_state.py` reported it as MISSING FROM
DB — drift — so `db_migrate.py upgrade head` refused to run. The guard blocked
the one operation that would have resolved the finding. And even with a clean
schema, "stamp behind head" exited 1, which the preflight also read as drift.

Now: objects owed by revisions after the stamp are PENDING (exit 3), the
preflight proceeds on 3, and --stamp refuses to declare pending revisions
applied while their objects are missing.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _load(name, rel):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def verify():
    return _load("_verify_pending_under_test", "scripts/verify_migration_state.py")


@pytest.fixture(scope="module")
def migrate():
    return _load("_db_migrate_under_test", "scripts/db_migrate.py")


class TestPendingObjects:
    def test_table_created_after_the_stamp_is_pending(self, verify):
        """The real chain: stamped 0024, 0025 creates incident_evidence."""
        tables, _cols = verify._pending_objects("om_db", "0024_feed_discrepancy_site_level")
        assert "incident_evidence" in tables

    def test_nothing_pending_at_head(self, verify):
        head = verify._disk_head("om_db")
        assert verify._pending_objects("om_db", head) == (set(), set())

    def test_unstamped_database_gets_no_exemption(self, verify):
        """No stamp means no way to know what ran — the schema-file-built case
        the guard exists for stays blocked."""
        assert verify._pending_objects("om_db", None) == (set(), set())

    def test_tables_before_the_stamp_are_not_pending(self, verify):
        tables, _ = verify._pending_objects("om_db", "0024_feed_discrepancy_site_level")
        assert "feed_discrepancy_daily" not in tables
        assert "incident_tracker" not in tables

    def test_parser_recognises_both_table_and_column_spellings(self, verify, tmp_path, monkeypatch):
        versions = tmp_path / "x_db" / "versions"
        versions.mkdir(parents=True)
        (versions / "0001_base.py").write_text('op.execute("CREATE TABLE IF NOT EXISTS base (id int)")')
        (versions / "0002_new.py").write_text(
            'op.create_table("widgets", sa.Column("id", sa.Integer))\n'
            'op.execute("CREATE TABLE IF NOT EXISTS gadgets (id int);'
            ' ALTER TABLE base ADD COLUMN IF NOT EXISTS note TEXT")\n'
            'op.add_column("base", sa.Column("flag", sa.Boolean))')
        monkeypatch.setattr(verify, "MIGRATION_DIR", tmp_path)
        tables, cols = verify._pending_objects("x_db", "0001_base")
        assert tables == {"widgets", "gadgets"}
        assert cols == {"base.note", "base.flag"}


class TestPreflightReadsExitCodes:
    @pytest.fixture(autouse=True)
    def _no_db(self, migrate, monkeypatch):
        monkeypatch.setattr(migrate, "_is_empty", lambda db: False)
        self.migrate = migrate

    def _run_with_rc(self, monkeypatch, rc):
        import subprocess
        monkeypatch.setattr(subprocess, "run",
                            lambda *a, **k: SimpleNamespace(returncode=rc, stdout="", stderr=""))

    def test_pending_exit_3_proceeds(self, monkeypatch, capsys):
        self._run_with_rc(monkeypatch, 3)
        assert self.migrate._preflight_upgrade(["om_db"]) is True
        assert "safe to upgrade" in capsys.readouterr().out

    def test_drift_exit_1_still_blocks(self, monkeypatch):
        self._run_with_rc(monkeypatch, 1)
        assert self.migrate._preflight_upgrade(["om_db"]) is False

    def test_unverifiable_exit_2_still_blocks(self, monkeypatch):
        self._run_with_rc(monkeypatch, 2)
        assert self.migrate._preflight_upgrade(["om_db"]) is False

    def test_clean_exit_0_proceeds(self, monkeypatch):
        self._run_with_rc(monkeypatch, 0)
        assert self.migrate._preflight_upgrade(["om_db"]) is True


def test_stamp_refuses_a_pending_gap():
    """--stamp on a database missing pending objects would mark them applied
    forever. The refusal must sit inside the --stamp branch."""
    src = (ROOT / "scripts" / "verify_migration_state.py").read_text()
    stamp_block = src.split("    if args.stamp:")[1].split("── STAMPING ──")[0]
    assert "pending_dbs" in stamp_block and "refused" in stamp_block


class TestPendingParserReadsStringConstants:
    def test_adjacent_string_literals_are_one_statement(self, verify, tmp_path, monkeypatch):
        """0018_entity_calendar_status wrote its ALTER as two adjacent literals;
        the column read as DRIFT and upgrade refused (rehearsal on a production
        copy, 2026-11-10)."""
        versions = tmp_path / "x_db" / "versions"; versions.mkdir(parents=True)
        (versions / "0001_base.py").write_text('op.execute("CREATE TABLE IF NOT EXISTS t (id int)")')
        (versions / "0002_split.py").write_text(
            'op.execute(\n    "ALTER TABLE t "\n    "ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT \'active\';"\n)\n')
        monkeypatch.setattr(verify, "MIGRATION_DIR", tmp_path)
        _tables, cols = verify._pending_objects("x_db", "0001_base")
        assert cols == {"t.status"}

    def test_one_alter_adding_several_columns(self, verify, tmp_path, monkeypatch):
        versions = tmp_path / "x_db" / "versions"; versions.mkdir(parents=True)
        (versions / "0001_base.py").write_text('op.execute("CREATE TABLE IF NOT EXISTS t (id int)")')
        (versions / "0002_multi.py").write_text(
            '_SQL = """\nALTER TABLE t\n    ADD COLUMN IF NOT EXISTS a TEXT,\n    ADD COLUMN IF NOT EXISTS b DATE;\n"""\nop.execute(_SQL)\n')
        monkeypatch.setattr(verify, "MIGRATION_DIR", tmp_path)
        _tables, cols = verify._pending_objects("x_db", "0001_base")
        assert cols == {"t.a", "t.b"}

    def test_every_real_pending_migration_declares_what_the_schema_file_gained(self, verify):
        """The real chains: everything the canonical schema has beyond the
        previous head must be seen as pending, or deploy is blocked."""
        _t, cols = verify._pending_objects("office_manager_db", "0016_dashboard_usage")
        assert {"cash_balances.as_of_date", "entity_calendar_events.status"} <= cols
        _t, cols = verify._pending_objects("ap_db", "0004_historical_paid")
        assert {"invoices.content_sha256", "invoices.intake_note"} <= cols
