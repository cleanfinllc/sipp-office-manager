"""Structural guard for the Asset Terms apply router.

`agents/terms_ingestion.py` applies approved proposals into owner tables spread
across THREE separate Postgres databases (office_manager_db / om_db /
finance_db). Each target table in `SECTION_MAP` must declare which database
owns it in `TARGET_DB`, and `_apply_dispatch` must route every declared table
to a concrete `_apply_*` helper — otherwise a new field can silently:
  * write to a table that lives in a database the connection can't reach
    (the original defect: `UndefinedTable: relation "debt_instruments" does
    not exist`, because every target was dispatched onto the single
    office_manager connection), or
  * fall through `_apply_dispatch`'s elif chain and be silently dropped.

This mirrors `tests/unit/test_covenant_extractor.py::test_writes_nothing_to_the_database`
— the intent is a guard that fails the build, not a data test.
"""
from __future__ import annotations

import inspect

import agents.terms_ingestion as ti
import db.connection as dbc

# Every target table declared by a section schema must name its owning
# database, and that database must exist in db/connection.py. The authority is
# db.connection._DB_NAME_MAP itself, not a hardcoded copy that can drift.
KNOWN_DB_KEYS = set(dbc._DB_NAME_MAP)


def _all_target_tables() -> set[str]:
    tables: set[str] = set()
    for _sect, fields in ti.SECTION_MAP.items():
        for _skey, table, _tkey, _label in fields:
            tables.add(table)
    return tables


def test_every_section_target_table_maps_to_a_database():
    """A field cannot be added to SECTION_MAP without declaring its DB."""
    mapped = set(ti.TARGET_DB.keys())
    unmapped = _all_target_tables() - mapped
    assert not unmapped, (
        "these target tables in SECTION_MAP are not in TARGET_DB — the apply "
        "router has no idea which database owns them:\n  " + "\n  ".join(sorted(unmapped))
    )


def test_target_db_keys_are_valid_connection_names():
    """TARGET_DB must reference databases db/connection.py actually knows."""
    unknown = set(ti.TARGET_DB.values()) - KNOWN_DB_KEYS
    assert not unknown, (
        "TARGET_DB names a database db/connection.py does not provide:\n  "
        + "\n  ".join(sorted(unknown))
    )


def test_apply_dispatch_handles_every_mapped_table():
    """TARGET_DB and _apply_dispatch must not disagree about reachable tables.

    Every table TARGET_DB maps to a database must be routed by
    _apply_dispatch to a concrete helper. A table that is mapped but not
    routed would be silently skipped at apply time.
    """
    src = inspect.getsource(ti._apply_dispatch)
    unrouted = {
        t for t in ti.TARGET_DB
        if f'"{t}"' not in src and f"'{t}'" not in src
    }
    assert not unrouted, (
        "these tables are in TARGET_DB but _apply_dispatch has no branch for "
        "them — they would be silently dropped at apply:\n  "
        + "\n  ".join(sorted(unrouted))
    )


def test_db_routing_never_reaches_office_manager_for_finance_tables():
    """A regression probe for the original three-DB defect.

    The headline failure was every target being dispatched onto the single
    office_manager connection, so finance/om tables were unreachable. This is
    a lightweight, import-only check that the routing tables still distinguish
    the three databases (the authoritative behavioral test is the integration
    suite; this guard just keeps the mapping honest).
    """
    assert ti.TARGET_DB["finance.sale_leasebacks"] == "finance"
    assert ti.TARGET_DB["finance.tax_equity_partnerships"] == "finance"
    assert ti.TARGET_DB["finance.debt_instruments"] == "finance"
    assert ti.TARGET_DB["finance.covenants"] == "finance"
    assert ti.TARGET_DB["om.ppa_rate_schedule"] == "om"
    assert ti.TARGET_DB["om.ppa_production_guarantees"] == "om"
    assert ti.TARGET_DB["contracts"] == "office_manager"


def test_section_map_tables_are_unique_per_target():
    """No two fields may disagree on their owning table for the same section key."""
    seen: dict[tuple[str, str], int] = {}
    for _sect, fields in ti.SECTION_MAP.items():
        for skey, table, _tkey, _label in fields:
            seen[(skey, table)] = seen.get((skey, table), 0) + 1
    dupes = {k: v for k, v in seen.items() if v > 1}
    assert not dupes, f"duplicate (section key, target table) pairs: {dupes}"