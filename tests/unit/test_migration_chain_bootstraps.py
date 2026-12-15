"""The migration chain must be able to build every table the schema file declares.

`db/schema_postgres.sql` and the Alembic chain are two descriptions of the same
schema, and until 2026-08-12 nobody had ever checked they agreed — because
nothing ever built a database from the chain. `db_migrate.py upgrade head`
refused to run against an empty database (it read "expected tables are missing"
as drift), so the one operation that would have exposed the divergence was the
one operation that could not be performed.

Measured the day it was finally run, by building one cluster from
`alembic upgrade head` and another from `apply_schema.py --apply` and diffing
them column by column:

  * 6 tables the chain never created (`as_built_documents`,
    `inspection_findings`, `qbo_class_aliases`, `weather_daily`, `claims`,
    `investor_entitlements`)
  * 35 columns present in the file and absent from the chain, including
    `site_registry.entity_type` — which decides what counts as a project
    company — and `runs.code_version`
  * six finance tables built in an OLDER, incompatible shape: the chain's
    `slb_schedule.slb_id` was a foreign key onto `sale_leasebacks.id`, a column
    the file does not have at all

This test is the cheap, always-on half of that check: every table the schema
file declares must be created somewhere in its owning database's chain. It is
static — no database, no container — so it runs in the normal suite and cannot
be skipped into irrelevance.

The full column-level equivalence is verified live, against real Postgres, in
`docs/internal/CLOUD_SQL_MIGRATION_PLAN.md` §2; that needs a container and is a manual
gate. This one catches the shape of failure that actually happened: a table
added to the schema file with no accompanying migration.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db.apply_schema import ALL_DBS, table_owner_map  # noqa: E402

#: Tables the chain legitimately never creates.
#: `alembic_version` is Alembic's own bookkeeping, created by Alembic itself.
_NOT_CHAIN_CREATED = {"alembic_version"}

#: The chain creates tables two ways and a parser that knows only one is a
#: parser that reports phantom gaps: raw ``op.execute("CREATE TABLE ...")`` and
#: Alembic's own ``op.create_table("name", ...)`` (37 of the latter).
_CREATE_RES = (
    re.compile(r"CREATE TABLE IF NOT EXISTS\s+([a-z_][a-z0-9_]*)", re.I),
    re.compile(r"""op\.create_table\(\s*["']([a-z_][a-z0-9_]*)["']""", re.I),
)


def _tables_created_by_chain(db: str) -> set[str]:
    """Every table name any migration in `db`'s chain creates."""
    versions = ROOT / "migrations" / db / "versions"
    found: set[str] = set()
    for path in sorted(versions.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for rx in _CREATE_RES:
            found |= set(rx.findall(text))
    return found


def test_the_parser_finds_something():
    """Guard on the guard: a regex that matched nothing would make every
    assertion below trivially pass, which is precisely how the original
    divergence stayed invisible."""
    created = {db: _tables_created_by_chain(db) for db in ALL_DBS}
    total = sum(len(v) for v in created.values())
    assert total > 60, f"chain parser found only {total} CREATE TABLE statements"
    assert created["om_db"], "om_db chain appears to create no tables"


def test_every_schema_file_table_is_created_by_its_chain():
    """The invariant that rotted: a table declared in `schema_postgres.sql` must
    be creatable by running that database's migrations from empty.

    If this fails, someone added a table to the schema file without a migration.
    A database built from the file will have it and a database built from the
    chain will not — and since the live databases are built from the file, the
    gap only surfaces when someone tries to bootstrap a new environment.
    """
    owners = table_owner_map()
    missing: list[str] = []
    for db in ALL_DBS:
        canonical = {t for t, o in owners.items() if o == db} - _NOT_CHAIN_CREATED
        created = _tables_created_by_chain(db)
        for t in sorted(canonical - created):
            missing.append(f"{db}.{t}")

    assert not missing, (
        f"{len(missing)} table(s) in db/schema_postgres.sql that NO migration "
        f"creates:\n  " + "\n  ".join(missing)
        + "\n\nA database built from the schema file will have these; one built "
          "by `db_migrate.py upgrade head` will not. Add a migration, or the "
          "next environment bootstrapped from the chain is silently incomplete."
    )


def test_each_chain_has_exactly_one_head():
    """Two migrations independently declaring the same `down_revision` is a
    branch, and `alembic upgrade head` / the container's cold-start migrate
    cannot resolve an ambiguous "head" between them.

    Measured live 2026-08-15: 0013_prompts_user_id_int and
    0013_rag_documents_scope_key were developed on separate branches, each
    correctly chained after 0012_reconcile_schema_file at the time, and only
    collided once both merged to main — production's office_manager_db had
    already independently drifted onto one of the two RIGHT before this was
    caught by hand. Fixed by renumbering rag_documents_scope_key to 0014 and
    re-chaining it after prompts_user_id_int; this pins it so the next
    parallel-branch collision fails CI instead of reaching main.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    for db in ALL_DBS:
        versions_dir = ROOT / "migrations" / db / "versions"
        if not versions_dir.exists():
            continue
        cfg = Config()
        cfg.set_main_option("script_location", str(ROOT / "migrations" / db))
        script = ScriptDirectory.from_config(cfg)
        heads = script.get_heads()
        assert len(heads) == 1, (
            f"{db}: {len(heads)} migration heads {heads} — two migrations "
            f"claim the same down_revision. `alembic upgrade head` cannot "
            f"resolve this; re-chain one after the other.")


def test_reconcile_migrations_are_guarded():
    """The 2026-08-12 reconcile migrations must stay no-ops on live databases.

    They exist to bring a chain-built database up to the schema file, and they
    run against every existing database too. Each destructive statement is
    therefore guarded — `IF EXISTS` / `IF NOT EXISTS`, and for the finance
    table recreates, a marker-column check plus a row-count refusal. An
    unguarded DROP here would delete populated finance tables on a live
    cluster.
    """
    recon = [
        ROOT / "migrations/om_db/versions/0022_reconcile_schema_file.py",
        ROOT / "migrations/office_manager_db/versions/0012_reconcile_schema_file.py",
        ROOT / "migrations/finance_db/versions/0006_reconcile_schema_file.py",
    ]
    for path in recon:
        assert path.exists(), f"missing reconcile migration: {path.name}"
        src = path.read_text(encoding="utf-8")
        # Only the executable SQL block — the module docstring DISCUSSES these
        # statements, and a scan over prose flags its own rationale.
        _, _, tail = src.partition('_SQL = """')
        sql, _, _ = tail.partition('"""')
        assert sql.strip(), f"{path.name}: no _SQL block found"
        for stmt, guard in (("ADD COLUMN", "IF NOT EXISTS"),
                            ("DROP COLUMN", "IF EXISTS"),
                            ("CREATE TABLE", "IF NOT EXISTS")):
            for line in sql.splitlines():
                code = line.split("--")[0]
                if stmt in code:
                    assert guard in code, (
                        f"{path.name}: unguarded `{stmt}` — {line.strip()}")

    _, _, tail = recon[-1].read_text(encoding="utf-8").partition('_SQL = """')
    finance, _, _ = tail.partition('"""')
    assert "refusing to drop" in finance, (
        "the finance reconcile drops and recreates tables; it must refuse when "
        "the table holds rows, or a live cluster loses finance data")
    assert finance.count("DROP TABLE") == finance.count("RAISE EXCEPTION"), (
        "every DROP TABLE in the finance reconcile needs its own row-count "
        "refusal alongside it")
