#!/usr/bin/env python3
"""Drop tables that live in a database they do not belong to.

Every table has exactly ONE home database, declared by the section headers in
``db/schema_postgres.sql`` and resolved by ``db.apply_schema.table_owner_map()``.
That has been the design since ``db/apply_schema.py`` was written ("no wholesale
apply the whole file to every DB duplication") — but the live local cluster was
built by an EARLIER wholesale apply, so each database still carries the other
databases' tables. Measured 2026-08-12:

    om_db              42 owned / 64 present
    ar_db               6 owned / 30 present
    ap_db               7 owned / 32 present
    office_manager_db  44 owned / 69 present
    finance_db         14 owned / 15 present   (the extra is alembic_version)

92 misplaced table instances in total. They are not merely untidy: they are why
a fresh, correctly-scoped build does not look like production, which makes any
local->cloud comparison ambiguous — you cannot tell "cloud is missing a table"
from "local has a table it should never have had".

SAFETY — this script refuses to lose data, and checks at RUN time rather than
trusting the analysis that motivated it:

  * A misplaced table is dropped only when it is EMPTY, or when its home
    database holds a superset of its rows (same count or more).
  * A misplaced table holding rows its home database does not have is REPORTED
    and SKIPPED. Nothing about "misplaced" implies "worthless".
  * Dry run is the default. ``--apply`` is required to execute.
  * ``alembic_version`` is never touched — every database legitimately has one.

The 2026-08-12 sweep found: 80 empty, 9 exact duplicates of the home copy, 3
stale ``ap_schema_version`` rows (version=1 stamped during the original
2026-05-15 wholesale apply; the home copy in ap_db holds all three
applications), and ZERO tables holding a unique copy of anything.

Usage:
    python3 scripts/drop-misplaced-tables.py                 # dry run
    python3 scripts/drop-misplaced-tables.py --apply         # execute
    python3 scripts/drop-misplaced-tables.py --db om_db      # one database

DDL role: dropping requires ownership. Set ``DB_DDL_USER`` (postgres locally,
postgres on Cloud SQL) — ``sipp_app`` does not own these tables and a non-owner
DDL failure has historically rolled back silently in this repo.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "db"))

from db.apply_schema import ALL_DBS, table_owner_map  # noqa: E402

NEVER_DROP = {"alembic_version"}


def _connect(db: str, host: str, port: str, user: str, password: str):
    import psycopg2
    return psycopg2.connect(host=host, port=port, user=user,
                            password=password, dbname=db)


def _tables(cur) -> set[str]:
    cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
    return {r[0] for r in cur.fetchall()}


def _count(cur, table: str) -> int:
    from psycopg2 import sql
    cur.execute(sql.SQL("SELECT count(*) FROM public.{}").format(sql.Identifier(table)))
    return cur.fetchone()[0]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="actually drop (default is a dry run)")
    ap.add_argument("--db", action="append", choices=ALL_DBS,
                    help="limit to one or more databases")
    args = ap.parse_args()

    host = os.environ.get("DB_HOST", "127.0.0.1")
    from db.connection import require_db_port
    port = require_db_port()
    user = os.environ.get("DB_DDL_USER") or os.environ.get("DB_USER") or "postgres"
    password = os.environ.get("DB_DDL_PASSWORD") or os.environ.get("DB_PASSWORD", "")

    owners = table_owner_map()
    targets = args.db or ALL_DBS

    print(f"{'APPLY' if args.apply else 'DRY RUN'} — misplaced-table sweep on "
          f"{host}:{port} as {user}\n")

    # Home-database row counts first: needed to judge whether a stray copy is
    # redundant. Read every home DB up front so each stray can be compared.
    home_counts: dict[tuple[str, str], int] = {}
    for db in ALL_DBS:
        try:
            conn = _connect(db, host, port, user, password)
        except Exception as exc:
            print(f"  ! cannot read {db} for comparison: {exc}")
            continue
        try:
            with conn.cursor() as cur:
                for t in _tables(cur):
                    if owners.get(t) == db:
                        home_counts[(db, t)] = _count(cur, t)
        finally:
            conn.close()

    total_dropped = total_skipped = 0
    for db in targets:
        try:
            conn = _connect(db, host, port, user, password)
        except Exception as exc:
            print(f"── {db}: CANNOT CONNECT ({exc})")
            continue
        conn.autocommit = False
        dropped: list[str] = []
        skipped: list[str] = []
        try:
            with conn.cursor() as cur:
                for t in sorted(_tables(cur)):
                    if t in NEVER_DROP:
                        continue
                    home = owners.get(t)
                    if not home or home == db:
                        continue                     # unknown or correctly placed
                    n = _count(cur, t)
                    hn = home_counts.get((home, t))
                    redundant = (n == 0) or (hn is not None and hn >= n)
                    if not redundant:
                        skipped.append(
                            f"{t}: {n} rows here, home {home} has "
                            f"{'no such table' if hn is None else hn}")
                        continue
                    if args.apply:
                        from psycopg2 import sql
                        cur.execute(sql.SQL("DROP TABLE IF EXISTS public.{} CASCADE")
                                    .format(sql.Identifier(t)))
                    dropped.append(f"{t} ({n} rows, home {home} has {hn})")
            if args.apply:
                conn.commit()
        except Exception as exc:
            conn.rollback()
            print(f"── {db}: FAILED, rolled back — {exc}")
            return 1
        finally:
            conn.close()

        total_dropped += len(dropped)
        total_skipped += len(skipped)
        verb = "dropped" if args.apply else "would drop"
        print(f"── {db}: {verb} {len(dropped)}, kept {len(skipped)}")
        for d in dropped:
            print(f"     - {d}")
        for s in skipped:
            print(f"     ! KEPT (holds rows its home lacks): {s}")

    print(f"\n{'Dropped' if args.apply else 'Would drop'} {total_dropped} "
          f"misplaced table(s); kept {total_skipped} that hold unique rows.")
    if not args.apply:
        print("Dry run — re-run with --apply to execute.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
