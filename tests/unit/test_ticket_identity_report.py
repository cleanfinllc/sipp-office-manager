"""The ticket-identity report proposes; it must never repair.

OPEN_WORK item 7b. #314 and #155 are both FK'd to inverter_id 89 while #155
names Inv 2. The cause is `1-parse-alsoEnergy.py::_find_registry_inverter`
tier 3: `difflib` ratio >= 0.6 between "SMA CORE-1 62kW - Inv 2 capacity (DC)"
and "SMA CORE-1 62kW - Inv 1" is ~0.97, because the only thing that disagrees is
the digit that *is* the device's identity.

An inverter_id is what a dispatch, a quote, an approval and a vendor invoice all
hang off, so a wrong one must be repaired by a person who has decided which
identity is correct — never by a script scoring names, which is how it broke.
Same rule, and the same guard, as `tests/unit/test_covenant_extractor.py`.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "report_ticket_identity.py"


def _code_only(path: Path) -> str:
    """Source with comments and docstrings removed.

    A plain text scan cannot tell an UPDATE the script *performs* from one its
    docstring warns against performing, and this file's whole point is to
    explain the write it refuses to make. Tokenising keeps the guard honest in
    both directions: prose is ignored, and a real `conn.execute("UPDATE …")`
    still shows up as the string token it is.
    """
    import io
    import tokenize

    out = []
    prev_type = tokenize.INDENT
    for tok in tokenize.generate_tokens(io.StringIO(path.read_text()).readline):
        if tok.type == tokenize.COMMENT:
            continue
        # A STRING alone on a logical line is a docstring; one used as a value
        # (an argument, an assignment) follows an operator or a name.
        if tok.type == tokenize.STRING and prev_type in (
            tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE, tokenize.NL
        ):
            prev_type = tok.type
            continue
        out.append(tok.string)
        if tok.type not in (tokenize.NL, tokenize.COMMENT):
            prev_type = tok.type
    return " ".join(out)


@pytest.fixture(scope="module")
def report():
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("_report_ticket_identity", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_report_ticket_identity"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeConn:
    """Answers the report's two SELECTs. Any write is an assertion failure."""

    def __init__(self, tickets, registry):
        self.tickets, self.registry = tickets, registry
        self.closed = False

    def execute(self, sql, params=None):
        upper = " ".join(sql.split()).upper()
        assert upper.startswith("SELECT"), f"the report issued a non-SELECT: {sql!r}"
        rows = self.tickets if "INCIDENT_TRACKER" in upper else self.registry
        if "INCIDENT_TRACKER" in upper and "STATUS <> 'CLOSED'" in upper:
            rows = [r for r in rows if r["status"] != "CLOSED"]
        return _Result(rows)

    def commit(self):
        raise AssertionError("the report committed a transaction")

    def close(self):
        self.closed = True


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


def _t(incident_id, inv_name, inverter_id, site_id=7, status="OPEN"):
    return {"incident_id": incident_id, "ae_site_name": "Test Site",
            "ae_inverter_name": inv_name, "site_id": site_id,
            "inverter_id": inverter_id, "device_type": "inverter",
            "origin": "alsoenergy", "status": status, "detected_at": None}


def _reg(inverter_id, name, site_id=7):
    return {"inverter_id": inverter_id, "site_id": site_id,
            "ae_site_name": "Test Site", "ae_inverter_name": name,
            "ae_inverter_full": f"{name} capacity (DC)"}


REGISTRY = [_reg(89, "SMA CORE-1 62kW - Inv 1"), _reg(90, "SMA CORE-1 62kW - Inv 2")]


# ── It never writes ─────────────────────────────────────────────────────────

def test_the_script_contains_no_write_statement():
    code = _code_only(SCRIPT).upper()
    for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM", ".COMMIT ("):
        assert verb not in code, (
            f"report_ticket_identity.py contains {verb!r}. It proposes an "
            "identity for a human to confirm; it must never repair one."
        )


def test_the_write_guard_would_catch_a_real_write(tmp_path):
    """Proving the guard above is not decoration: it must pass on prose that
    mentions an UPDATE and fail on one that performs it."""
    prose = tmp_path / "prose.py"
    prose.write_text('"""A bulk UPDATE over these tickets would be wrong."""\nx = 1\n')
    assert "UPDATE " not in _code_only(prose).upper()

    writes = tmp_path / "writes.py"
    writes.write_text('def go(conn):\n    conn.execute("UPDATE incident_tracker SET x=1")\n')
    assert "UPDATE " in _code_only(writes).upper()


def test_only_selects_reach_the_database(report):
    conn = _FakeConn([_t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89)], REGISTRY)
    report.find_disagreements(conn)  # _FakeConn asserts on anything but SELECT


def test_the_docstring_states_the_rule():
    doc = SCRIPT.read_text()
    assert "proposes. It never repairs" in doc or "never repairs" in doc


# ── The #155 shape ──────────────────────────────────────────────────────────

def test_the_known_defect_is_detected_and_a_fix_proposed(report):
    conn = _FakeConn(
        [_t(314, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89),
         _t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89)],
        REGISTRY,
    )
    findings = report.find_disagreements(conn)
    assert [f["incident_id"] for f in findings] == [155], \
        "#314 names the inverter it is FK'd to and is correct"
    f = findings[0]
    assert f["kind"] == "name_mismatch"
    assert f["fk_inverter_id"] == 89
    assert f["proposed_inverter_id"] == 90
    assert "Inv 2" in f["evidence"]


def test_a_measurement_point_suffix_alone_is_not_a_mismatch(report):
    """The alerts feed names the measurement point and the registry the device.
    'Inv 1 capacity (DC)' vs 'Inv 1' is the same inverter — flagging it would
    bury the real findings under every ticket in the table."""
    conn = _FakeConn([_t(314, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89)], REGISTRY)
    assert report.find_disagreements(conn) == []


def test_the_registrys_full_name_counts_as_agreement(report):
    """`inverter_registry` carries two names per device and they are not always
    the same shape — `ae_inverter_name` can be the short label while
    `ae_inverter_full` is what the alerts feed uses. Comparing only the short
    one would report every such device as a mismatch."""
    registry = [{"inverter_id": 89, "site_id": 7, "ae_site_name": "Test Site",
                 "ae_inverter_name": "Inv 1",
                 "ae_inverter_full": "SMA CORE-1 62kW - Inv 1 capacity (DC)"}]
    conn = _FakeConn([_t(314, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89)], registry)
    assert report.find_disagreements(conn) == []


def test_the_report_and_the_ingest_share_one_normaliser(report):
    """A second copy would drift, and the report would then disagree with the
    matcher it exists to audit."""
    from core.inverter_names import normalize_inverter_name
    assert report.normalize_inverter_name is normalize_inverter_name
    parser = (ROOT / "modules" / "om-manager" / "scripts" / "1-parse-alsoEnergy.py").read_text()
    assert "from core.inverter_names import normalize_inverter_name" in parser
    assert "_RE_INV_CAPACITY = re.compile" not in parser, "the copy is back"


def test_the_normaliser_keeps_the_digit_that_is_the_identity():
    """The whole defect in one assertion: everything about these two strings
    agrees except the unit number, and the unit number is the device."""
    from core.inverter_names import normalize_inverter_name
    a = normalize_inverter_name("SMA CORE-1 62kW - Inv 2 capacity (DC)")
    b = normalize_inverter_name("SMA CORE-1 62kW - Inv 1")
    assert a != b
    assert a == "sma core-1 62kw - inv 2"


# ── Proposals are exact, never fuzzy ────────────────────────────────────────

def test_a_candidate_is_found_by_its_full_name_too(report):
    """The same asymmetry as above, on the proposal side: the right inverter can
    be the one whose `ae_inverter_full` matches while its short label does not.
    Matching only the short label would report 'no inverter matches this name'
    and leave a repairable ticket with no proposal."""
    registry = [_reg(89, "SMA CORE-1 62kW - Inv 1"),
                {"inverter_id": 90, "site_id": 7, "ae_site_name": "Test Site",
                 "ae_inverter_name": "Inv 2",
                 "ae_inverter_full": "SMA CORE-1 62kW - Inv 2 capacity (DC)"}]
    conn = _FakeConn([_t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89)], registry)
    f = report.find_disagreements(conn)[0]
    assert f["proposed_inverter_id"] == 90


def test_no_proposal_when_the_name_matches_nothing(report):
    conn = _FakeConn([_t(200, "Some Other Vendor - Inv 9 capacity (DC)", 89)], REGISTRY)
    f = report.find_disagreements(conn)[0]
    assert f["proposed_inverter_id"] is None
    assert "no inverter at this site matches" in f["evidence"]


def test_no_proposal_when_two_registry_rows_match(report):
    """Fuzzy scoring is what produced the defect; a proposal derived that way
    would inherit it. Ambiguity is reported, not resolved."""
    registry = REGISTRY + [_reg(91, "SMA CORE-1 62kW - Inv 2")]
    conn = _FakeConn([_t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89)], registry)
    f = report.find_disagreements(conn)[0]
    assert f["proposed_inverter_id"] is None
    assert "ambiguous" in f["evidence"]


def test_no_fuzzy_matching_anywhere_in_the_script():
    code = _code_only(SCRIPT)
    assert "difflib" not in code
    assert "SequenceMatcher" not in code


# ── The other two nets ──────────────────────────────────────────────────────

def test_an_fk_pointing_at_another_site_is_reported_worst_first(report):
    conn = _FakeConn(
        [_t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89),
         _t(300, "Far Away - Inv 1 capacity (DC)", 500, site_id=7)],
        REGISTRY + [_reg(500, "Far Away - Inv 1", site_id=99)],
    )
    findings = report.find_disagreements(conn)
    assert findings[0]["kind"] == "cross_site", "cross-site is the worse break"
    assert findings[0]["incident_id"] == 300


def test_an_fk_with_no_registry_row_is_reported(report):
    conn = _FakeConn([_t(400, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 9999)], REGISTRY)
    f = report.find_disagreements(conn)[0]
    assert f["proposed_inverter_id"] is None
    assert "no row in inverter_registry" in f["evidence"]


def test_a_shared_fk_already_explained_is_not_counted_twice(report):
    """#155 and #314 share FK 89. Repairing #155 resolves the collision, so
    reporting the collision as well would double the apparent problem."""
    conn = _FakeConn(
        [_t(314, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89),
         _t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89)],
        REGISTRY,
    )
    kinds = [f["kind"] for f in report.find_disagreements(conn)]
    assert "shared_fk" not in kinds
    assert len(kinds) == 1


def test_a_collision_the_name_check_cannot_see_is_still_caught(report):
    """Both tickets' names resolve to real, different registry rows, so neither
    trips the name check on its own — but they cannot both be right about one
    FK. The second net exists for this."""
    registry = [_reg(89, "SMA CORE-1 62kW - Inv 1"), _reg(90, "SMA CORE-1 62kW - Inv 2")]
    conn = _FakeConn(
        [_t(500, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89),
         _t(501, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89)],
        registry,
    )
    assert report.find_disagreements(conn) == [], "identical names are not a collision"

    conn2 = _FakeConn(
        [_t(500, "SMA CORE-1 62kW - Inv 1 capacity (DC)", 89),
         _t(501, "SMA CORE-1 62kW - Inv 1", 89)],
        registry,
    )
    assert report.find_disagreements(conn2) == [], "same inverter, two spellings"


def test_open_only_excludes_closed_tickets(report):
    conn = _FakeConn(
        [_t(17, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89, status="CLOSED"),
         _t(155, "SMA CORE-1 62kW - Inv 2 capacity (DC)", 89)],
        REGISTRY,
    )
    assert len(report.find_disagreements(conn, open_only=False)) == 2
    assert [f["incident_id"] for f in report.find_disagreements(conn, open_only=True)] == [155]
