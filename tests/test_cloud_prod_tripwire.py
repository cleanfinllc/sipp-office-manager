"""Read-only tripwire for the cloud target — no accidental production writes.

Section 8.3 of the dual-target design makes a permanent test out of what used to
be a manual before/after check: under ``SIPP_TEST_TARGET=cloud`` this records row
counts on sensitive tables at session start (through the cloud-sql-proxy
fixture) and asserts they are unchanged at session end. A bucket-C write that
slipped past ``assert_writes_allowed`` would surface here as a hard failure
instead of undetectable drift in production data.

This is deliberately read-only (count(*)) and deliberately skip-based when the
proxy/ADC is unavailable, following the repo's "a suite runs whenever its
prerequisites are present" rule. Under ``local`` it is a complete no-op.

Prereq note: the tables live under different ``db.connection`` modules; if a
table is genuinely absent on the target we record **None** and exclude it from
the comparison rather than failing the snapshot on a schema surprise.
"""
from __future__ import annotations

import pytest

from tests import target

# (db.connection module, table) pairs most likely to be touched by an accidental
# write — a generous net, exactly the tables §8.3 names.
_MONITORED = (
    ("om", "site_registry"),
    ("office_manager", "dashboard_users"),
    ("office_manager", "runs"),
)


def _row_count(row) -> int:
    """Extract the count from a query row regardless of row factory (tuple or
    psycopg2 RealDictRow/dict-like)."""
    if row is None:
        return None
    if isinstance(row, (tuple, list)):
        return int(row[0])
    if hasattr(row, "values"):
        vals = list(row.values())
        return int(vals[0]) if vals else None
    return int(row)


def _snapshot() -> dict:
    """Current row counts keyed by ``module.table``. Missing/unreachable tables
    record ``None`` and are excluded from comparison (can't tell if they moved if
    we cannot read them). Table names are queried **unqualified** — the
    ``db.connection`` module already selects the right database (e.g. ``om`` ->
    ``om_db``), and schema-qualified names break against production where the
    tables live in the default search path."""
    import os
    from db.connection import get_connection
    counts: dict = {}
    for module, table in _MONITORED:
        key = f"{module}.{table}"
        try:
            with get_connection(module) as conn:
                row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
                counts[key] = _row_count(row)
        except Exception as exc:
            counts[key] = None
            if os.environ.get("SIPP_TRIPWIRE_DEBUG"):
                print(f"tripwire snapshot {key} FAILED: {type(exc).__name__}: {exc}")
    return counts


@pytest.fixture(scope="session", autouse=True)
def _cloud_prod_tripwire(cloud_db_env):
    """Session before/after row-count guard for cloud target runs."""
    if not target.is_cloud():
        yield  # generator fixtures must yield at least once; no-op under local
        return
    before = _snapshot()
    yield
    after = _snapshot()

    # Two distinct failure shapes, and neither may pass silently:
    #   - "unreadable" (before or after is None) means the guard could not
    #     verify this table at all — auth/connectivity broke, or it broke and
    #     never recovered. A write COULD have happened in that blind window;
    #     treating None-vs-None as "no diff" (the old behaviour) is exactly
    #     the bug S1 hit: the guard's own `before` snapshot came back None for
    #     every monitored table (Secret Manager auth was already broken at
    #     session start) and the assertion below passed with an empty dict,
    #     so the ONLY signal that the guard was broken came from the separate
    #     `test_tripwire_armed` check, not from this fixture.
    #   - "changed" means both counts were read successfully and disagree —
    #     this is the real "a write leaked through" case.
    unreadable = {
        k: (before[k], after.get(k))
        for k in before
        if before[k] is None or after.get(k) is None
    }
    changed = {
        k: (before[k], after[k])
        for k in before
        if before[k] is not None
        and after.get(k) is not None
        and before[k] != after[k]
    }
    assert not unreadable, (
        "CLOUD TRIPWIRE COULD NOT VERIFY production row counts for one or more "
        f"monitored tables (before, after): {unreadable}. Treat this run as "
        "UNVERIFIED, not clean — a write could have happened during the "
        "unreadable window. Likely cause: DB auth/connectivity broke, not a "
        "data change — see tests/TARGET_MATRIX.md and "
        "docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md §6."
    )
    assert not changed, (
        "CLOUD TARGET CHANGED PRODUCTION ROW COUNTS during the test run: "
        f"{changed}. A bucket-C write leaked through despite the writes gate — "
        "see tests/TARGET_MATRIX.md and docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md §6."
    )


def test_tripwire_armed():
    """Prove the guard actually ran under cloud (one reported test so the user
    sees the snapshot worked, rather than a silent no-op). Local is a no-op.

    Fails if ANY monitored table is unreadable, not just if all of them are —
    a partial read used to pass silently here too."""
    if not target.is_cloud():
        pytest.skip("production tripwire only arms under SIPP_TEST_TARGET=cloud")
    snap = _snapshot()
    unreadable = sorted(k for k, v in snap.items() if v is None)
    assert not unreadable, (
        f"cloud tripwire could not read monitored table(s) {unreadable}: {snap} — "
        "cannot guarantee a write-free run"
    )
    # The real guard is the session `_cloud_prod_tripwire` fixture; this test
    # merely makes the before/after window visible in the run output.
    print(f"tripwire snapshot protected {len(snap)} tables: {sorted(snap)}")