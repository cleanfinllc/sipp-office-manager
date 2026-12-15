"""The apply path must write what the proposal says, or skip loudly.

Every case here is a bug that reported success while losing the value, which is
the failure mode this area keeps producing: the proposal row goes to 'applied',
the document goes to 'applied', QA counts it as applied — and the number never
reached the disk. A status is not evidence; only the emitted SQL is.

These are unit tests against a recording fake connection, so they pin the SQL
itself rather than the outcome of a live upsert (the cross-database behaviour is
covered by tests/integration/test_terms_ingestion_api.py).
"""
from __future__ import annotations

import pytest

import agents.terms_ingestion as ti


class _Cur:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []


class _Conn:
    """Records every statement; returns a canned row for the first SELECT."""

    def __init__(self, existing=None):
        self.calls: list[tuple[str, tuple]] = []
        self._existing = existing

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), tuple(params or ())))
        if sql.strip().upper().startswith("SELECT"):
            return _Cur(self._existing)
        return _Cur(None)

    def statements(self, verb):
        return [(s, p) for s, p in self.calls if s.upper().startswith(verb)]


# ── I-2: guarantee INSERT must carry the proposal's own field ────────────────

@pytest.mark.parametrize("field,col,value,expected_idx", [
    ("shortfall_rate", "shortfall_rate", "0.045", 3),
    ("guaranteed_kwh_per_year", "guaranteed_value", "1200000", 1),
])
def test_guarantee_insert_writes_the_proposed_field(field, col, value, expected_idx):
    """No existing row: the INSERT must carry THIS field's value.

    The old code seeded only guaranteed_value and hardcoded
    measurement='rolling_12mo', shortfall_rate=0 — so applying a shortfall_rate
    to a project with no guarantee row stored 0.0 and reported 'applied'.
    """
    conn = _Conn(existing=None)
    row = {"key": f"guarantee.{field}", "project_co": "Acme Solar LLC"}
    ti._apply_guarantee(conn, row, value)
    inserts = conn.statements("INSERT")
    assert len(inserts) == 1, conn.calls
    _sql, params = inserts[0]
    # params: (project_co, guaranteed_value, measurement, shortfall_rate)
    assert params[0] == "Acme Solar LLC"
    assert float(params[expected_idx]) == float(value), (
        f"{field} was dropped by the INSERT defaults: {params}")


def test_guarantee_insert_keeps_defaults_for_untouched_columns():
    conn = _Conn(existing=None)
    ti._apply_guarantee(
        conn, {"key": "guarantee.shortfall_rate", "project_co": "Acme Solar LLC"}, "0.045")
    _sql, params = conn.statements("INSERT")[0]
    assert params[1] == 0, "guaranteed_value should stay at its default"
    assert params[2] == "rolling_12mo", "measurement should stay at its default"


def test_guarantee_update_touches_only_its_own_column():
    """Applying shortfall_rate must never overwrite guaranteed_value."""
    conn = _Conn(existing={"guarantee_id": 3})
    ti._apply_guarantee(
        conn, {"key": "guarantee.shortfall_rate", "project_co": "Acme Solar LLC"}, "0.045")
    updates = conn.statements("UPDATE")
    assert len(updates) == 1
    sql, params = updates[0]
    assert "SET shortfall_rate=" in sql, sql
    assert "guaranteed_value" not in sql, sql
    assert params == (0.045, 3)


def test_guarantee_rejects_unknown_field():
    with pytest.raises(ValueError):
        ti._apply_guarantee(_Conn(), {"key": "guarantee.bogus", "project_co": "X"}, "1")


# ── I-13: target_key holds a resolved discriminator, never a descriptor ──────

@pytest.mark.parametrize("descriptor,expected", [
    ("project_co+contract_type=ppa", "ppa"),
    ("project_co+contract_type=land_lease", "land_lease"),
    ("project_co+covenant_type=min_dscr", "min_dscr"),
    ("project_co", ""),
    ("project_co+effective_date", ""),
])
def test_target_key_descriptors_are_resolved(descriptor, expected):
    assert ti._resolve_target_key(descriptor, {}) == expected


def test_target_key_resolves_lender_and_lessor_from_the_same_document():
    by_key = {"funding.lender": {"proposed_value": "Test Bank"},
              "lease.lessor": {"proposed_value": "Landowner LLC"}}
    assert ti._resolve_target_key("project_co+lender", by_key) == "Test Bank"
    assert ti._resolve_target_key("project_co+lessor", by_key) == "Landowner LLC"


def test_target_key_is_empty_when_owner_field_absent():
    """An unresolvable lender persists '' so _apply_debt skips with a reason
    rather than fabricating a 'Lender' row."""
    assert ti._resolve_target_key("project_co+lender", {}) == ""


def test_no_section_map_descriptor_survives_resolution():
    """Structural: every target_key in SECTION_MAP resolves to a value."""
    survivors = []
    by_key = {"funding.lender": {"proposed_value": "L"},
              "lease.lessor": {"proposed_value": "R"}}
    for fields in ti.SECTION_MAP.values():
        for _skey, _table, tkey, _label in fields:
            resolved = ti._resolve_target_key(tkey, by_key)
            if resolved and ("+" in resolved or "=" in resolved):
                survivors.append(f"{tkey} -> {resolved}")
    assert not survivors, (
        "these target_key descriptors are persisted unresolved and can never "
        "match a real row: " + ", ".join(survivors))


# ── I-5: schedule regeneration must never fabricate a term ──────────────────

def test_regenerate_does_not_hardcode_a_term_or_scale_rates():
    """Pins the two fabrications removed from _regenerate_schedules."""
    import inspect
    import re as _re
    # Scan CODE only — a comment explaining the removed fabrication is not the
    # fabrication.
    src = "\n".join(_re.sub(r"#.*$", "", ln)
                    for ln in inspect.getsource(ti._regenerate_schedules).splitlines())
    assert "or 120" not in src, (
        "a hardcoded 120-month fallback invents a ten-year lease when "
        "term_years is NULL — skip instead")
    assert "* 100" not in src.replace("(100 if rate < 1 else 1)", ""), (
        "an unconditional x100 corrupts a rate already expressed in percent")
    # The DELETE must not precede the term guard, or an unknown term destroys
    # the existing schedule without rebuilding it.
    del_pos = src.index("DELETE FROM slb_schedule")
    guard_pos = src.index("skipped:no_term")
    assert guard_pos < del_pos, (
        "DELETE FROM slb_schedule runs before the no_term guard — an unknown "
        "term would destroy the existing schedule")


# ── I-14: qa_check verifies owner tables, not just its own bookkeeping ──────

def test_qa_check_maps_every_target_table_to_an_owner_table():
    missing = sorted(set(ti.TARGET_DB) - set(ti.OWNER_TABLE))
    assert not missing, (
        "qa_check cannot verify these target tables because OWNER_TABLE has no "
        "physical table for them: " + ", ".join(missing))


def test_owner_table_has_no_entries_without_a_database():
    orphans = sorted(set(ti.OWNER_TABLE) - set(ti.TARGET_DB))
    assert not orphans, (
        "OWNER_TABLE names tables with no owning database in TARGET_DB: "
        + ", ".join(orphans))


def test_qa_check_reports_owner_rows_and_mismatches():
    """qa_check must count REAL rows, and flag applied-but-absent."""
    import inspect
    src = inspect.getsource(ti.qa_check)
    assert "OWNER_TABLE" in src, "qa_check no longer verifies owner tables"
    assert "mismatches" in src, "qa_check must report applied-but-absent tables"
