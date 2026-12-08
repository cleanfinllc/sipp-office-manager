"""Integration test — Asset Terms AI ingestion full cycle against test DB.

Exercises: register a Drive document -> mock Gemini extract/reconcile ->
proposed fields -> approve -> apply -> verify the owner tables received the
values and proposals flipped to applied. Skips cleanly when the test Postgres
stack (docker-compose.test.yml) is not reachable, so the suite still runs in
DB-less environments.

Three additional cases cover the previously-unreachable databases (the tests
whose absence hid the whole cross-DB defect):
  - test_apply_cross_db_reaches_all_three: proposals targeting contracts.terms
    (office_manager), om.ppa_production_guarantees (om_db) and
    finance.debt_instruments (finance_db) all apply and land, document status
    'applied'.
  - test_apply_partial_savepoint_isolation: good/BAD/good proposals in ONE
    document on ONE connection, where the bad one fails INSIDE POSTGRES. This
    is the only shape that exercises the savepoint. Two earlier attempts did
    not: putting the good and bad proposals in separate documents (a bare
    rollback gives identical results), and using a proposal that raises in
    Python before issuing SQL (the transaction never aborts, so the following
    proposals succeed either way). Both passed with SAVEPOINT removed.
  - test_apply_all_failed_is_failed_and_not_destructive: nothing applied ->
    status 'failed', a reason recorded, and schedule regeneration (which
    DELETEs) does not run.

Run with the test stack up (conftest defaults to 127.0.0.1:15434, the port
docker-compose.test.yml publishes; override with SIPP_TEST_DB_PORT):
    docker compose -f docker-compose.test.yml up -d
    TERMS_INGEST_INTEGRATION=1 python -m pytest tests/integration/test_terms_ingestion_api.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest
# Bucket D (dual-target §6): writes finance.debt_instruments — financially
# load-bearing — so local-only permanently, even under --allow-cloud-writes.
from tests.target import financial_writes_local_only  # noqa: E402

pytestmark = financial_writes_local_only("writes finance.debt_instruments")

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# NOT opt-in: this writes to a database, so the honest gate is "is that
# database reachable", not "did you remember an env var". The rest of
# tests/integration/ runs by default and these four sat behind
# TERMS_INGEST_INTEGRATION=1, so the apply-router coverage that this repo cares
# most about was the part least likely to run.
from tests.capabilities import database_reason            # noqa: E402

_SKIP = database_reason("office_manager")
pytestmark = pytest.mark.skipif(bool(_SKIP), reason=_SKIP)

PROJECT = "Ingest Test LLC"


def _db_up(conn) -> bool:
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


@pytest.fixture()
def om_conn():
    from db.connection import get_connection
    conn = get_connection("office_manager")
    if not _db_up(conn):
        pytest.skip("office_manager DB not reachable")
    yield conn
    try:
        conn.close()
    except Exception:
        pass


@pytest.fixture()
def finance_conn():
    from db.connection import get_connection
    conn = get_connection("finance")
    if not _db_up(conn):
        pytest.skip("finance DB not reachable")
    yield conn
    try:
        conn.close()
    except Exception:
        pass


@pytest.fixture()
def om_db_conn():
    from db.connection import get_connection
    conn = get_connection("om")
    if not _db_up(conn):
        pytest.skip("om DB not reachable")
    yield conn
    try:
        conn.close()
    except Exception:
        pass


def _assert_sentinel_not_real(project: str) -> None:
    """Guard (owner decision #3): the synthetic project_co must never be a real
    entity, so a test failure can never corrupt tenant data."""
    from core.config_loader import get_config
    legal = {e.get("legal_name") for e in get_config("entities").get("entities", [])}
    assert project not in legal, (
        f"sentinel '{project}' is a REAL entity in config — refusing to run "
        "integration test against tenant data"
    )


def _try_delete(conn, sql: str, params: tuple) -> None:
    """Run a cleanup DELETE; on failure roll back so the transaction is usable."""
    try:
        conn.execute(sql, params)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _cleanup(om_conn, project: str) -> None:
    _try_delete(om_conn, "DELETE FROM asset_terms_field_proposals WHERE project_co = %s", (project,))
    _try_delete(om_conn,
                "DELETE FROM asset_terms_extractions WHERE document_id IN "
                "(SELECT id FROM asset_terms_documents WHERE project_co = %s)", (project,))
    _try_delete(om_conn, "DELETE FROM asset_terms_documents WHERE project_co = %s", (project,))


def _cleanup_all(om_conn, finance_conn, om_db_conn, project: str) -> None:
    _cleanup(om_conn, project)
    _try_delete(om_conn, "DELETE FROM contracts WHERE project_co = %s", (project,))
    _try_delete(om_conn, "DELETE FROM ppa_rate_schedule WHERE project_co = %s", (project,))
    _try_delete(om_db_conn, "DELETE FROM ppa_production_guarantees WHERE project_co = %s", (project,))
    _try_delete(finance_conn,
                "DELETE FROM debt_schedule WHERE instrument_id IN "
                "(SELECT id FROM debt_instruments WHERE project_co = %s)", (project,))
    _try_delete(finance_conn,
                "DELETE FROM covenants WHERE project_co = %s OR "
                "instrument_id IN (SELECT id FROM debt_instruments WHERE project_co = %s)",
                (project, project))
    _try_delete(finance_conn, "DELETE FROM debt_instruments WHERE project_co = %s", (project,))
    _try_delete(finance_conn,
                "DELETE FROM slb_schedule WHERE slb_id IN "
                "(SELECT slb_id FROM sale_leasebacks WHERE project_co = %s)", (project,))
    _try_delete(finance_conn, "DELETE FROM sale_leasebacks WHERE project_co = %s", (project,))
    _try_delete(finance_conn, "DELETE FROM tax_equity_partnerships WHERE project_co = %s", (project,))


def _register_and_propose(om_conn, project: str, category: str, filename: str,
                          extract_fields: dict, reconcile_fields: list) -> int:
    """Register a doc + mocked extract/reconcile -> propose. Returns doc_id."""
    import agents.terms_ingestion as ti

    # Unique bytes per document so the (sha256, project_co) dedupe does not
    # collapse distinct docs onto the first registration.
    data = f"%PDF-1.4 fake contract bytes {filename}".encode()
    doc_id = ti.register_document(
        project, category, filename, data,
        source="drive", stored_path=f"PDFs/Asset Terms/{filename}")

    def _fake_extract(doc, dbytes):
        return {"field": doc.filename, "pages": 0, "chunks": 0, "pages_read": 0,
                "fields": extract_fields}

    def _fake_reconcile(doc, extraction, siblings=()):
        return {"fields": reconcile_fields}

    with mock.patch.object(ti, "extract_document", side_effect=_fake_extract), \
         mock.patch.object(ti, "reconcile_document", side_effect=_fake_reconcile):
        ex = ti.extract_document(ti.find_document(doc_id), data)
        rec = ti.reconcile_document(ti.find_document(doc_id), ex, [])
        proposal_res = ti.propose_fields(ti.find_document(doc_id), ex, rec)
    assert proposal_res["proposals"] == len(reconcile_fields)
    return doc_id


def _approve_all(om_conn, doc_id: int) -> int:
    rows = om_conn.execute(
        "SELECT id FROM asset_terms_field_proposals "
        "WHERE document_id = %s AND status = 'pending'", (doc_id,)).fetchall()
    pids = [r["id"] for r in rows]
    for pid in pids:
        om_conn.execute(
            "UPDATE asset_terms_field_proposals SET status='approved' WHERE id = %s",
            (pid,))
    om_conn.commit()
    return len(pids)


def test_full_ingest_cycle(om_conn, finance_conn, om_db_conn):
    import agents.terms_ingestion as ti

    _assert_sentinel_not_real(PROJECT)
    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)

    # 1. Register a Drive-backed document (bytes stand in for the Drive read)
    doc_id = _register_and_propose(
        om_conn, PROJECT, "ppa", "PPA_Ingest_Test.pdf",
        {"ppa.rate_per_kwh": "0.085", "ppa.escalator_pct": "2.0"},
        [
            {"key": "ppa.rate_per_kwh", "proposed_value": "0.085", "confidence": 0.95,
             "page_ref": "p.3", "source_quote": '"...$0.085 per kWh..."'},
            {"key": "ppa.escalator_pct", "proposed_value": "2.0", "confidence": 0.9,
             "page_ref": "p.3", "source_quote": '"...escalation of 2.0%..."'},
        ])

    # 2. Approve both proposals — COMMIT so the apply step (which opens its own
    #    connection via ti._conn()) can see the approvals.
    assert _approve_all(om_conn, doc_id) == 2

    # 3. Apply — real upsert logic into the owner tables. Close the fixture
    #    connections first so apply_proposals (which opens its own office_manager
    #    + om + finance connections) does not exceed the connection pool max
    #    (deadlock: maxconn=5, 3 fixtures + 3 apply conns = 6).
    om_conn.close(); finance_conn.close(); om_db_conn.close()
    res = ti.apply_proposals(doc_id, reviewer="test@sipp.local")
    # Re-open fresh connections for the verification queries below.
    from db.connection import get_connection
    om_conn = get_connection("office_manager")
    finance_conn = get_connection("finance")
    om_db_conn = get_connection("om")
    assert res["status"] == "applied", f"apply failed: {res}"
    assert len(res["applied"]) == 2, f"apply failed: {res}"

    # 4. Verify the DB actually received the values.
    contract = om_conn.execute(
        "SELECT terms FROM contracts WHERE project_co = %s AND contract_type = 'ppa'",
        (PROJECT,)).fetchone()
    assert contract is not None, "contracts row was not written"
    terms = contract["terms"]
    if isinstance(terms, str):
        terms = json.loads(terms)
    assert terms.get("rate_per_kwh") in (0.085, "0.085")
    assert terms.get("escalator_pct") in (2.0, "2.0")

    # 5. QA payload reflects the applied rows.
    qa = ti.qa_check(PROJECT)
    assert qa["applied_rows"] == 2

    # Cleanup
    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)


def test_apply_cross_db_reaches_all_three(om_conn, finance_conn, om_db_conn):
    """Proposals target contracts.terms (office_manager), om.ppa_production_guarantees
    (om_db) and finance.debt_instruments (finance_db) — the databases the old
    single-connection apply could never reach. All must apply and land."""
    import agents.terms_ingestion as ti

    _assert_sentinel_not_real(PROJECT)
    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)

    # Seed a finance instrument for the sentinel so _apply_debt can resolve it
    # (the apply path no longer fabricates rows).
    seed = finance_conn.execute(
        "INSERT INTO debt_instruments (project_co, lender, principal, rate_pct, maturity_date) "
        "VALUES (%s, %s, 1000000, 5.5, '2035-01-01') RETURNING id",
        (PROJECT, "Test Bank")).fetchone()
    finance_conn.commit()
    assert seed is not None

    # ppa doc -> contracts.terms (office_manager) + guarantee (om_db)
    ppa_doc = _register_and_propose(
        om_conn, PROJECT, "ppa", "Cross_DB_PPA.pdf",
        {"ppa.rate_per_kwh": "0.085", "guarantee.guaranteed_kwh_per_year": "1200000"},
        [
            {"key": "ppa.rate_per_kwh", "proposed_value": "0.085", "confidence": 0.95,
             "page_ref": "p.2", "source_quote": '"...$0.085 per kWh..."'},
            {"key": "guarantee.guaranteed_kwh_per_year", "proposed_value": "1200000",
             "confidence": 0.9, "page_ref": "p.4",
             "source_quote": '"...annual production guarantee of 1,200,000 kWh..."'},
        ])
    # financing doc -> finance.debt_instruments (finance_db)
    fin_doc = _register_and_propose(
        om_conn, PROJECT, "financing", "Cross_DB_Financing.pdf",
        {"funding.lender": "Test Bank", "funding.rate_pct": "5.5",
         "funding.maturity_date": "2035-01-01"},
        [
            {"key": "funding.lender", "proposed_value": "Test Bank", "confidence": 0.98,
             "page_ref": "p.1", "source_quote": '"...Test Bank..."'},
            {"key": "funding.rate_pct", "proposed_value": "5.5", "confidence": 0.95,
             "page_ref": "p.1", "source_quote": '"...5.50% per annum..."'},
        ])
    assert _approve_all(om_conn, ppa_doc) == 2
    assert _approve_all(om_conn, fin_doc) == 2

    # Close fixture connections before apply to avoid the pool deadlock.
    om_conn.close(); finance_conn.close(); om_db_conn.close()
    res_ppa = ti.apply_proposals(ppa_doc, reviewer="test@sipp.local")
    from db.connection import get_connection
    om_conn = get_connection("office_manager")
    finance_conn = get_connection("finance")
    om_db_conn = get_connection("om")
    assert res_ppa["status"] == "applied", f"ppa apply failed: {res_ppa}"
    assert len(res_ppa["applied"]) == 2, f"ppa apply failed: {res_ppa}"

    om_conn.close(); finance_conn.close(); om_db_conn.close()
    res_fin = ti.apply_proposals(fin_doc, reviewer="test@sipp.local")
    om_conn = get_connection("office_manager")
    finance_conn = get_connection("finance")
    om_db_conn = get_connection("om")
    assert res_fin["status"] == "applied", f"financing apply failed: {res_fin}"
    assert len(res_fin["applied"]) == 2, f"financing apply failed: {res_fin}"

    # Verify rows landed in EACH database via its own connection.
    contract = om_conn.execute(
        "SELECT terms FROM contracts WHERE project_co = %s AND contract_type = 'ppa'",
        (PROJECT,)).fetchone()
    assert contract is not None, "contracts.terms was not written (office_manager_db)"

    guar = om_db_conn.execute(
        "SELECT guaranteed_value, measurement FROM ppa_production_guarantees "
        "WHERE project_co = %s", (PROJECT,)).fetchone()
    assert guar is not None, "ppa_production_guarantees was not written (om_db)"
    assert float(guar["guaranteed_value"]) == 1200000

    debt = finance_conn.execute(
        "SELECT lender, rate_pct, maturity_date FROM debt_instruments "
        "WHERE project_co = %s AND lender = %s", (PROJECT, "Test Bank")).fetchone()
    assert debt is not None, "debt_instruments was not updated (finance_db)"
    assert float(debt["rate_pct"]) == 5.5

    # Document statuses are honest 'applied' for both.
    st = om_conn.execute(
        "SELECT status FROM asset_terms_documents WHERE id = %s", (ppa_doc,)).fetchone()
    assert st["status"] == "applied"
    st_fin = om_conn.execute(
        "SELECT status FROM asset_terms_documents WHERE id = %s", (fin_doc,)).fetchone()
    assert st_fin["status"] == "applied"

    # Cleanup
    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)


def test_apply_partial_savepoint_isolation(om_conn, finance_conn, om_db_conn):
    """Good and bad proposals in ONE document, on ONE connection.

    This is the only shape that actually exercises the per-proposal SAVEPOINT.
    An earlier version of this test put the good and bad proposals in SEPARATE
    documents — two `apply_proposals` calls, one proposal each — where a bare
    `rollback()` produces byte-identical results. It could not have failed
    before the savepoints were added.

    The order below is load-bearing: a GOOD finance write, then a BAD finance
    write, then ANOTHER GOOD finance write on the SAME connection. Without
    savepoints the third proposal dies with InFailedSqlTransaction because the
    second poisoned the transaction. The document must end 'partially_applied'
    with the skip reason recorded.
    """
    import agents.terms_ingestion as ti
    from db.connection import get_connection

    _assert_sentinel_not_real(PROJECT)
    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)

    lender = "Savepoint Test Bank"
    finance_conn.execute(
        "INSERT INTO debt_instruments (project_co, lender, facility_type, principal, "
        "rate_pct, maturity_date) VALUES (%s,%s,'term_loan',1000000,5.0,'2035-01-01')",
        (PROJECT, lender))
    finance_conn.commit()

    # One document. proposed_value is stored as JSON, exactly as propose_fields
    # writes it.
    #
    # The bad proposal MUST fail inside POSTGRES, not in Python. A helper that
    # raises before issuing SQL (e.g. float("abc") while building params) leaves
    # the transaction perfectly usable, so the following proposals succeed with
    # or without savepoints and the test proves nothing. A non-date written to
    # debt_instruments.maturity_date raises `invalid input syntax for type date`
    # server-side, which aborts the transaction — that is the condition
    # SAVEPOINT exists to contain.
    proposals = [
        ("ppa.rate_per_kwh", "contracts.terms", "ppa", "0.085"),
        ("funding.rate_pct", "finance.debt_instruments", lender, "6.25"),
        ("funding.maturity_date", "finance.debt_instruments", lender, "NOT_A_DATE"),
        ("funding.principal", "finance.debt_instruments", lender, "2500000"),
        ("guarantee.guaranteed_kwh_per_year", "om.ppa_production_guarantees", "", "1200000"),
    ]
    doc_id = int(om_conn.execute(
        "INSERT INTO asset_terms_documents (project_co, category, source, filename, "
        "sha256, status) VALUES (%s,'financing','upload','Savepoint_Mixed.pdf',"
        "'savepointmixedsha','review') RETURNING id", (PROJECT,)).fetchone()["id"])
    for section, table, tkey, val in proposals:
        om_conn.execute(
            "INSERT INTO asset_terms_field_proposals (document_id, project_co, section, "
            "target_table, target_key, field_name, proposed_value, confidence, status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,0.9,'approved')",
            (doc_id, PROJECT, section, table, tkey, section, json.dumps(val)))
    om_conn.commit()

    om_conn.close(); finance_conn.close(); om_db_conn.close()
    res = ti.apply_proposals(doc_id, reviewer="test@sipp.local")
    om_conn = get_connection("office_manager")
    finance_conn = get_connection("finance")
    om_db_conn = get_connection("om")

    # The failure must be confined to its own proposal.
    for skip in res["skipped"]:
        assert "InFailedSqlTransaction" not in skip["reason"], (
            "a sibling proposal poisoned the transaction — savepoints are not "
            f"working: {res['skipped']}")
    assert res["status"] == "partially_applied", res
    assert set(res["applied"]) == {
        "ppa.rate_per_kwh", "funding.rate_pct", "funding.principal",
        "guarantee.guaranteed_kwh_per_year"}, res
    assert [s["key"] for s in res["skipped"]] == ["funding.maturity_date"], res

    # The write issued AFTER the failure, on the same connection, landed.
    debt_row = finance_conn.execute(
        "SELECT rate_pct, principal, maturity_date FROM debt_instruments "
        "WHERE project_co = %s AND lender = %s", (PROJECT, lender)).fetchone()
    assert float(debt_row["rate_pct"]) == 6.25, "pre-failure write lost"
    assert float(debt_row["principal"]) == 2500000, (
        "post-failure write lost — the savepoint did not isolate the failure")

    # The failed proposal wrote nothing: maturity_date keeps its seeded value.
    assert str(debt_row["maturity_date"]) == "2035-01-01", (
        "the rolled-back proposal changed maturity_date")

    # Cross-database siblings still applied.
    assert om_conn.execute(
        "SELECT terms FROM contracts WHERE project_co = %s AND contract_type = 'ppa'",
        (PROJECT,)).fetchone() is not None
    assert om_db_conn.execute(
        "SELECT guaranteed_value FROM ppa_production_guarantees WHERE project_co = %s",
        (PROJECT,)).fetchone() is not None

    # Status is honest AND carries the reason (a partially_applied document with
    # a NULL error_msg tells the reviewer nothing about what was dropped).
    st = om_conn.execute(
        "SELECT status, error_msg FROM asset_terms_documents WHERE id = %s",
        (doc_id,)).fetchone()
    assert st["status"] == "partially_applied"
    assert st["error_msg"], "partially_applied doc must carry the skip reason"

    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)


def test_apply_all_failed_is_failed_and_not_destructive(om_conn, finance_conn, om_db_conn):
    """A document where every proposal fails must report 'failed', carry a
    reason, and NOT run schedule regeneration — regeneration DELETEs schedules,
    so firing it on a no-op apply destroys existing rows."""
    import agents.terms_ingestion as ti
    from db.connection import get_connection

    _assert_sentinel_not_real(PROJECT)
    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)

    iid = int(finance_conn.execute(
        "INSERT INTO debt_instruments (project_co, lender, facility_type, principal, "
        "rate_pct, maturity_date) VALUES (%s,'Regen Bank','term_loan',1000000,5.0,"
        "'2035-01-01') RETURNING id", (PROJECT,)).fetchone()["id"])
    finance_conn.execute(
        "INSERT INTO debt_schedule (instrument_id, payment_date, beginning_balance, "
        "principal_payment, interest_payment, ending_balance) "
        "VALUES (%s,'2026-01-01',999,111,222,888)", (iid,))
    finance_conn.commit()

    doc_id = int(om_conn.execute(
        "INSERT INTO asset_terms_documents (project_co, category, source, filename, "
        "sha256, status) VALUES (%s,'financing','upload','All_Failed.pdf',"
        "'allfailedsha','review') RETURNING id", (PROJECT,)).fetchone()["id"])
    om_conn.execute(
        "INSERT INTO asset_terms_field_proposals (document_id, project_co, section, "
        "target_table, target_key, field_name, proposed_value, confidence, status) "
        "VALUES (%s,%s,'funding.rate_pct','finance.debt_instruments','',"
        "'funding.rate_pct',%s,0.9,'approved')",
        (doc_id, PROJECT, json.dumps("7.0")))
    om_conn.commit()

    om_conn.close(); finance_conn.close(); om_db_conn.close()
    res = ti.apply_proposals(doc_id, reviewer="test@sipp.local")
    om_conn = get_connection("office_manager")
    finance_conn = get_connection("finance")
    om_db_conn = get_connection("om")

    assert res["applied"] == [], res
    assert res["status"] == "failed", res
    assert res["regenerated"] == [], "regeneration must not run when nothing applied"
    assert int(finance_conn.execute(
        "SELECT COUNT(*) AS n FROM debt_schedule WHERE instrument_id = %s",
        (iid,)).fetchone()["n"]) == 1, "the existing schedule was destroyed"
    st = om_conn.execute(
        "SELECT status, error_msg FROM asset_terms_documents WHERE id = %s",
        (doc_id,)).fetchone()
    assert st["status"] == "failed"
    assert st["error_msg"]

    _cleanup_all(om_conn, finance_conn, om_db_conn, PROJECT)