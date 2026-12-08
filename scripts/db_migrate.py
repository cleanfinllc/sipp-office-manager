#!/usr/bin/env python3
"""DB migration CLI — wraps Alembic for all 4 SIPP databases.

Each database has its own migration history in alembic/{db_name}/versions/.
This script runs all 4 by default, or a single one with --db.

Usage:
    python3 scripts/db_migrate.py upgrade head          # apply all pending migrations
    python3 scripts/db_migrate.py upgrade head --db om_db  # one DB only
    python3 scripts/db_migrate.py current               # show current revision per DB
    python3 scripts/db_migrate.py history --db om_db    # show revision history
    python3 scripts/db_migrate.py downgrade -1 --db om_db  # roll back one revision
    python3 scripts/db_migrate.py revision --message "add_foo" --db om_db  # new revision

Prerequisites:
    - Cloud SQL proxy must be running: python scripts/cloud-sql-proxy.py start
    - DB_PASSWORD env var or Secret Manager `db-password` secret accessible
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Project root so `from alembic._env_shared import ...` works
ROOT = Path(__file__).parent.parent.resolve()
sys.path.insert(0, str(ROOT))

from alembic import command
from alembic.config import Config

DATABASES = ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]
ALEMBIC_DIR = ROOT / "migrations"


def _cfg(db_name: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR / db_name))
    cfg.set_main_option("db_name", db_name)
    return cfg


def _run_on(dbs: list[str], fn, *args, **kwargs) -> int:
    """Run fn(cfg, *args) on each DB. Returns 0 if all pass, 1 on first error."""
    ok = True
    for db in dbs:
        print(f"\n── {db} ──")
        try:
            fn(_cfg(db), *args, **kwargs)
        except Exception as e:
            print(f"  ERROR: {e}", file=sys.stderr)
            ok = False
    return 0 if ok else 1


def _is_empty(db: str) -> bool:
    """True when `db` holds no application tables at all.

    An EMPTY database is not drift — it is the bootstrap case, and the only
    state in which the whole chain is supposed to run. `alembic_version` alone
    still counts as empty: a stamped-but-tableless database is what
    `--stamp` on a fresh cluster produces, and it should still bootstrap.
    """
    try:
        import psycopg2
        from migrations._env_shared import _build_dsn
        conn = psycopg2.connect(_build_dsn(db))
    except Exception:
        return False        # cannot tell -> fall through to the drift check
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public' "
                        "AND tablename <> 'alembic_version'")
            return cur.fetchone()[0] == 0
    except Exception:
        return False
    finally:
        conn.close()


def _preflight_upgrade(dbs: list[str]) -> bool:
    """Refuse `upgrade` when a DB would run migrations that already applied.

    A schema-file-built database (docker/init-db.sh) has the canonical shape but
    a missing/stale alembic_version. Running `upgrade head` against it executes
    migrations whose CREATE TABLEs already exist, which aborts the chain exactly
    as 0008 did on the live database. The preflight imports
    verify_migration_state and blocks with explicit verification/stamp
    instructions. Returns True when safe to proceed.

    **An EMPTY database is exempt, and that exemption matters more than it
    looks.** The check reads "tables the migrations expect are missing" as
    drift, which is true of a schema-file build with a stale stamp — and
    equally true of a database with nothing in it at all. So `upgrade head`
    refused to bootstrap, which meant the chain was NEVER run from empty, which
    meant its drift from `db/schema_postgres.sql` accumulated unseen: measured
    2026-08-12, the chain was missing 6 tables and 35 columns and built six
    finance tables in an older, incompatible shape. A guard that prevents the
    only operation that would have exposed the problem is worse than no guard.

    The hazard it exists for is real and is unchanged: tables present WITHOUT a
    matching stamp still blocks.
    """
    import os
    import subprocess
    import sys

    empty = [db for db in dbs if _is_empty(db)]
    if empty and len(empty) == len(dbs):
        print(f"  (bootstrap: {', '.join(empty)} empty — running the full chain)")
        return True
    if empty:
        print(f"  (bootstrap: {', '.join(empty)} empty; checking the rest for drift)")

    env = os.environ.copy()
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_migration_state.py")],
        capture_output=True, text=True, env=env,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 3:
        # The schema matches canonical up to the stamped revision and the DB
        # lacks exactly what the revisions after it create: the normal state
        # on the day a migration ships, and the one `upgrade head` exists for.
        # Until 2026-11-09 this read as drift and blocked the deploy of every
        # new-table migration through this path.
        print("  (pending revisions create objects the database lacks — "
              "safe to upgrade; proceeding)")
        return True
    if proc.returncode == 4:
        # Schema clean, every database stamped at a recorded revision, and the
        # pending revisions create nothing the verifier can see missing — a
        # DROP or a data fix. Exit 3 never fires for those, so a drop-only
        # revision was reported as drift and refused (found 2026-11-13 before
        # it reached production). A database with tables and NO stamp is still
        # exit 1 and still blocks.
        print("  (stamp behind head, schema clean — pending revisions create "
              "nothing; safe to upgrade; proceeding)")
        return True
    if proc.returncode == 2:
        # Exit 2 is "could not check" (no DB_PASSWORD, connection refused,
        # unparseable schema) — NOT drift. Reporting it as drift sent the
        # operator chasing a schema problem that did not exist while, under
        # `--action all` (migrations non-fatal), the deploy exited green with
        # ZERO migrations applied. An unverifiable state blocks with its own
        # message and never masquerades as either drift or success.
        print(
            "\nERROR: migration state could not be VERIFIED (verify exit 2 — "
            "connection/credentials/parse failure, not drift):\n",
            file=sys.stderr,
        )
        for stream in (proc.stderr, proc.stdout):
            if stream.strip():
                print(stream[-2000:], file=sys.stderr)
        print("Fix the connection/credentials (DB_HOST/DB_PORT/DB_PASSWORD) "
              "and re-run.", file=sys.stderr)
        return False
    if empty:
        # Some empty, some not: the verifier reported drift for the empty ones,
        # which is exactly the false positive above. Do not block on that alone.
        print("  (drift reported, but some databases are empty — verify manually "
              "with scripts/verify_migration_state.py if this is unexpected)",
              file=sys.stderr)
    print(
        "\nERROR: drift found before upgrade — running migrations against a "
        "schema-file-built DB would abort mid-chain (the 0008 failure).\n"
        "1) python3 scripts/verify_migration_state.py   # shows the drift\n"
        "2) Resolve drift, OR if the DB already holds the canonical shape:\n"
        "   python3 scripts/verify_migration_state.py --stamp  # verify is clean, then stamp\n"
        "3) Re-run upgrade head.",
        file=sys.stderr,
    )
    if proc.stdout.strip():
        print(proc.stdout[-4000:], file=sys.stderr)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="SIPP DB migration CLI (Alembic wrapper)")
    parser.add_argument("cmd", choices=["upgrade", "downgrade", "current", "history", "revision", "stamp"],
                        help="Alembic command")
    parser.add_argument("target", nargs="?", default=None,
                        help="Revision target (e.g. head, -1, base). Required for upgrade/downgrade.")
    parser.add_argument("--db", choices=DATABASES, default=None,
                        help="Target a single database (default: all 4)")
    parser.add_argument("--message", "-m", default=None,
                        help="Message for new revision (used with 'revision' command)")
    args = parser.parse_args()

    dbs = [args.db] if args.db else DATABASES

    if args.cmd == "upgrade":
        target = args.target or "head"
        if not _preflight_upgrade(dbs):
            return 1
        return _run_on(dbs, command.upgrade, target)

    elif args.cmd == "downgrade":
        if not args.target:
            print("ERROR: downgrade requires a target (e.g. -1, base)", file=sys.stderr)
            return 1
        return _run_on(dbs, command.downgrade, args.target)

    elif args.cmd == "current":
        return _run_on(dbs, command.current)

    elif args.cmd == "history":
        return _run_on(dbs, command.history)

    elif args.cmd == "stamp":
        target = args.target or "head"
        return _run_on(dbs, command.stamp, target)

    elif args.cmd == "revision":
        if not args.db:
            print("ERROR: 'revision' requires --db to target a single database", file=sys.stderr)
            return 1
        msg = args.message or "migration"
        try:
            command.revision(_cfg(args.db), message=msg)
        except Exception as e:
            print(f"  ERROR: {e}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
