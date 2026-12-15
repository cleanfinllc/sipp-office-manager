#!/usr/bin/env python3
"""Section-scoped application of db/schema_postgres.sql.

`schema_postgres.sql` is organised into sections, each headed by a comment like

    -- ===== V2 DEBT TABLES (finance_db) ============================

The database that owns a section is taken from the ``(xxx_db)`` tag in the header
(falling back to the four v1 section titles). Every table therefore lives in
exactly one database — no wholesale "apply the whole file to every DB" duplication.

Use ``split_schema_by_db()`` to get ``{db_name: sql_text}`` (pure, testable) and
``main()`` / ``apply_scoped()`` to actually run it against a live cluster.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent / "schema_postgres.sql"

ALL_DBS = ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]

# Section headers like:  -- ===== TITLE (xxx_db) =====================
_HEADER_RE = re.compile(r"^--\s+=====\s+(.+?)\s+=+\s*$")

# v1 sections whose header carries no (xxx_db) tag → map by title
_V1_TITLE_DB = [
    ("OM MANAGER", "om_db"),
    ("AR CHECKER", "ar_db"),
    ("AP CHECKER", "ap_db"),
    ("OFFICE MANAGER", "office_manager_db"),
]


def _db_for_title(title: str) -> str | None:
    m = re.search(r"\(([a-z_]+_db)\b", title)
    if m:
        return m.group(1)
    up = title.upper()
    for needle, db in _V1_TITLE_DB:
        if needle in up:
            return db
    return None


def split_schema_by_db(schema_text: str | None = None) -> dict[str, str]:
    """Return ``{db_name: concatenated SQL for that DB}``.

    Any preamble before the first DB-resolved section (extensions, file header)
    is applied to *every* database so shared prerequisites still run.
    """
    if schema_text is None:
        schema_text = SCHEMA_PATH.read_text()

    preamble: list[str] = []
    buckets: dict[str, list[str]] = {db: [] for db in ALL_DBS}
    current_db: str | None = None

    for line in schema_text.splitlines():
        m = _HEADER_RE.match(line)
        if m:
            db = _db_for_title(m.group(1))
            if db is not None:
                current_db = db
            # headers that don't resolve keep the current section
        if current_db is None:
            preamble.append(line)
        else:
            buckets[current_db].append(line)

    pre = "\n".join(preamble).strip()
    out: dict[str, str] = {}
    for db, lines in buckets.items():
        body = "\n".join(lines).strip()
        out[db] = (pre + "\n\n" + body).strip() + "\n" if pre else body + "\n"
    return out


def table_owner_map(schema_text: str | None = None) -> dict[str, str]:
    """Return ``{table_name: owner_db}`` parsed from the scoped split.

    Tables in the (untagged) preamble are owned by every DB and reported as ALL.
    """
    owners: dict[str, str] = {}
    for db, lines in _section_buckets(schema_text).items():
        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)", "\n".join(lines)):
            owners[m.group(1)] = db
    for t in re.findall(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)", _preamble_text(schema_text)):
        owners.setdefault(t, "ALL")
    return owners


def _preamble_text(schema_text: str | None) -> str:
    if schema_text is None:
        schema_text = SCHEMA_PATH.read_text()
    out, current = [], None
    for line in schema_text.splitlines():
        m = _HEADER_RE.match(line)
        if m and _db_for_title(m.group(1)):
            current = True
        if current is None:
            out.append(line)
    return "\n".join(out)


def _section_buckets(schema_text: str | None) -> dict[str, list[str]]:
    if schema_text is None:
        schema_text = SCHEMA_PATH.read_text()
    buckets: dict[str, list[str]] = {db: [] for db in ALL_DBS}
    current_db = None
    for line in schema_text.splitlines():
        m = _HEADER_RE.match(line)
        if m:
            db = _db_for_title(m.group(1))
            if db:
                current_db = db
        if current_db:
            buckets[current_db].append(line)
    return buckets


# DDL (schema apply) prefers an explicit DDL role. On a fresh local volume the
# databases are owned by sipp_app (docker/init-db.sh CREATEd them with
# OWNER sipp_app), so DB_USER is the right default there; on Cloud SQL the
# tables are owned by postgres, so deployments set DB_DDL_USER=postgres. The
# key change is that the DDL path no longer silently swallows a non-owner
# failure — it raises loudly with the owning-role hint.
DDL_USER = (
    os.environ.get("DB_DDL_USER")
    or os.environ.get("DB_USER")
    or "sipp_app"
)


def apply_scoped(host="127.0.0.1", port=5432, user=None, password=None,
                 dbs=None):
    """Apply each DB's section to that database via psycopg2.

    Defaults to the DDL user (DB_DDL_USER or DB_USER or sipp_app) and its
    password (DB_DDL_PASSWORD, falling back to DB_PASSWORD). A failed
    statement raises loudly with the owning role hint — never swallowed.

    ``dbs`` limits the apply to a subset. It exists because the CLI's ``--db``
    flag otherwise filtered only the extension step and then wrote all five
    databases anyway — a flag that half-applies is worse than no flag, since
    the operator believes they scoped the change.
    """
    import psycopg2
    user = user or DDL_USER
    password = password or os.environ.get("DB_DDL_PASSWORD") or os.environ.get("DB_PASSWORD", "")
    per_db = split_schema_by_db()
    for db, sql in per_db.items():
        if dbs and db not in dbs:
            continue
        if not sql.strip():
            continue
        try:
            conn = psycopg2.connect(host=host, port=port, user=user,
                                    password=password, dbname=db)
        except psycopg2.OperationalError as exc:
            raise SystemExit(
                f"FATAL: could not connect as DDL user '{user}' to {db}: {exc}\n"
                f"  Set DB_DDL_USER (default postgres) to a role that owns or "
                f"can ALTER {db}'s tables, and DB_DDL_PASSWORD for it."
            )
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                try:
                    cur.execute(sql)
                except psycopg2.Error as exc:
                    raise SystemExit(
                        f"FATAL: DDL failed on {db} as '{user}'. sipp_app does not "
                        f"own these tables; run with DB_DDL_USER=<owner|postgres> "
                        f"(silent rollback was the historical failure mode).\n"
                        f"  {exc}"
                    )
            print(f"  [apply_schema] {db}: applied {sql.count('CREATE TABLE')} tables")
        finally:
            conn.close()


def ensure_vector_extension(host: str, port: int, user: str, password: str,
                            dbs: list[str] | None = None) -> None:
    """``CREATE EXTENSION IF NOT EXISTS vector`` in every target database.

    Extensions are PER-DATABASE. ``office_manager_db.rag_documents`` declares
    ``embedding vector(768)``, so without this the apply dies with
    ``type "vector" does not exist`` — and because ``apply_scoped`` raises
    ``SystemExit`` on the first failure, the loop stops there and the databases
    after it (``finance_db``) are never populated at all. Discovered while
    validating the bootstrap in a clean-room container, 2026-08-12.

    On Cloud SQL the extension must also be available on the instance
    (PostgreSQL 15+ with pgvector enabled) before this will succeed.
    """
    import psycopg2
    for db in (dbs or ALL_DBS):
        conn = psycopg2.connect(host=host, port=port, user=user,
                                password=password, dbname=db)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        except Exception as exc:
            raise SystemExit(
                f"FATAL: could not create the 'vector' extension in {db} as "
                f"'{user}': {exc}\n"
                f"  office_manager_db.rag_documents needs vector(768). On Cloud "
                f"SQL, enable pgvector on the instance first."
            )
        finally:
            conn.close()
        print(f"  [apply_schema] {db}: vector extension present")


def main() -> int:
    """CLI for the schema apply.

    This did not exist until 2026-08-12: ``__main__`` only PRINTED the
    ownership map, so the documented "apply the schema" deploy step had no
    runnable entry point and had to be driven from a Python snippet. That is
    also why OPEN_WORK §8's columns never reached Cloud SQL.

    Dry run is the default — it shows which database owns what and changes
    nothing.
    """
    import argparse
    ap = argparse.ArgumentParser(description="Apply db/schema_postgres.sql, scoped per database.")
    ap.add_argument("--apply", action="store_true",
                    help="actually apply (default: print the ownership map only)")
    ap.add_argument("--db", action="append", choices=ALL_DBS,
                    help="limit to one or more databases")
    ap.add_argument("--host", default=os.environ.get("DB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("DB_PORT", "5432")))
    args = ap.parse_args()

    owners = table_owner_map()
    by_db: dict[str, list[str]] = {}
    for t, db in sorted(owners.items()):
        by_db.setdefault(db, []).append(t)

    if not args.apply:
        for db in ALL_DBS + ["ALL"]:
            if db in by_db:
                print(f"\n{db} ({len(by_db[db])}):")
                print("  " + " ".join(by_db[db]))
        print("\nDry run — re-run with --apply to write the schema.")
        return 0

    user = DDL_USER
    password = os.environ.get("DB_DDL_PASSWORD") or os.environ.get("DB_PASSWORD", "")
    print(f"APPLY — schema on {args.host}:{args.port} as {user}\n")
    ensure_vector_extension(args.host, args.port, user, password, args.db)
    apply_scoped(host=args.host, port=args.port, user=user, password=password,
                 dbs=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
