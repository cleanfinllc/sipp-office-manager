"""The case file against real Postgres — the SQL actually runs.

The unit test proves the assembly logic; this proves the queries are valid
against the real schema (column names, ``?`` conversion, date casts). It seeds
its own synthetic site/inverter/ticket and removes them afterwards.

Skips with a NAMED reason when the test stack is absent.
"""
from __future__ import annotations

import os

import pytest

psycopg2 = pytest.importorskip("psycopg2")

PORT = int(os.environ.get("SIPP_TEST_DB_PORT", "15434"))
DSN = dict(host="127.0.0.1", port=PORT, user="sipp_app", password="sipp_local",
           connect_timeout=3)
PROJECT_CO = "__case_file_test_llc"


def _connect(dbname: str):
    try:
        return psycopg2.connect(dbname=dbname, **DSN)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test Postgres not reachable on 127.0.0.1:{PORT}: {exc}")


def _cleanup(cur):
    """Delete in FK order; the suite can leave rows behind a crashed run."""
    cur.execute(
        "DELETE FROM dispatch_log WHERE incident_id IN "
        "(SELECT incident_id FROM incident_tracker WHERE ae_site_name = %s)",
        ("__case_file_test_site",))
    cur.execute(
        "DELETE FROM incident_evidence WHERE incident_id IN "
        "(SELECT incident_id FROM incident_tracker WHERE ae_site_name = %s)",
        ("__case_file_test_site",))
    cur.execute("DELETE FROM incident_tracker WHERE ae_site_name = %s",
                ("__case_file_test_site",))
    cur.execute(
        "DELETE FROM inverter_registry WHERE site_id IN "
        "(SELECT site_id FROM site_registry WHERE project_co = %s)", (PROJECT_CO,))
    cur.execute("DELETE FROM site_registry WHERE project_co = %s", (PROJECT_CO,))


@pytest.fixture()
def seeded():
    conn = _connect("om_db")
    with conn.cursor() as cur:
        _cleanup(cur)
        cur.execute(
            "INSERT INTO site_registry (project_co, short_name, entity_type, "
            "system_kw_dc, ppa_rate_per_kwh) VALUES (%s,'CASETEST','spv',250.0,0.12) "
            "RETURNING site_id", (PROJECT_CO,))
        site_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO inverter_registry (site_id, ae_site_name, ae_inverter_name, "
            "model_string, rated_kw) VALUES (%s,%s,%s,'TEST-MODEL',50.0) "
            "RETURNING inverter_id",
            (site_id, "__case_file_test_site", "INV-A"))
        inverter_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO incident_tracker (ae_site_name, ae_inverter_name, site_id, "
            "inverter_id, device_type, fault_type, fault_details, status, priority, "
            "detected_at, origin) "
            "VALUES (%s,%s,%s,%s,'inverter','comms','no data','MONITORING','HIGH',"
            "NOW() - INTERVAL '3 days','alsoenergy') RETURNING incident_id",
            ("__case_file_test_site", "INV-A", site_id, inverter_id))
        incident_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO incident_evidence (incident_id, message_id, kind, summary) "
            "VALUES (%s,'m-seed-1','service_report','seeded evidence')",
            (incident_id,))
        cur.execute(
            "INSERT INTO dispatch_log (incident_id, action, mode, to_email, subject) "
            "VALUES (%s,'dispatch','send','vendor@example.com','seeded dispatch')",
            (incident_id,))
    conn.commit()
    from db.connection import CompatibleConnection
    yield CompatibleConnection(conn), incident_id
    with conn.cursor() as cur:
        _cleanup(cur)
    conn.commit()
    conn.close()


def test_builds_from_real_schema(seeded):
    from core.om_case.case_file import Connections, build_case_file, render

    conn, incident_id = seeded
    case = build_case_file(
        incident_id,
        conns=Connections(om=conn, ap=None, office_manager=None),
        mail=None,
    )

    assert case.ticket["incident_id"] == incident_id
    assert case.asset["site"]["project_co"] == PROJECT_CO
    assert case.asset["inverter"]["model_string"] == "TEST-MODEL"
    assert [r.data["message_id"] for r in case.evidence] == ["m-seed-1"]
    assert [r.data["action"] for r in case.dispatch] == ["dispatch"]
    assert case.thread_status == "not_requested"   # no mail provider supplied
    text = render(case)
    assert "seeded evidence" in text
    assert "seeded dispatch" in text


def test_as_of_excludes_rows_created_later(seeded):
    from core.om_case.case_file import Connections, build_case_file

    conn, incident_id = seeded
    case = build_case_file(
        incident_id,
        conns=Connections(om=conn),
        mail=None,
        as_of="2000-01-01T00:00:00",
    )
    assert case.dispatch == []
    assert case.evidence == []
