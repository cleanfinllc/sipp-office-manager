"""Connection-slot exhaustion is transient; every other connect error is not.

2026-11-10: 13 jobs started together against the 25-connection Cloud SQL
instance; three crashed with "remaining connection slots are reserved" and one
carried on after its pool failed to build.
"""
from __future__ import annotations

import pytest

import db.connection as dbc

SLOT = "FATAL:  remaining connection slots are reserved for non-replication superuser connections"


def test_slot_exhaustion_is_retried_then_succeeds():
    calls, sleeps = [], []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError(SLOT)
        return "conn"

    assert dbc._with_slot_retry(fn, "t", sleep=sleeps.append) == "conn"
    assert sleeps == [2, 4]


def test_gives_up_after_the_bounded_retries():
    sleeps = []
    with pytest.raises(RuntimeError, match="remaining connection slots"):
        dbc._with_slot_retry(lambda: (_ for _ in ()).throw(RuntimeError(SLOT)),
                             "t", sleep=sleeps.append)
    assert sleeps == list(dbc._CONNECT_RETRY_DELAYS)
    assert sum(sleeps) <= 30


@pytest.mark.parametrize("msg", ["password authentication failed for user",
                                 "could not translate host name",
                                 "database \"x\" does not exist"])
def test_other_errors_raise_immediately(msg):
    sleeps = []
    with pytest.raises(RuntimeError, match=msg.split()[0]):
        dbc._with_slot_retry(lambda: (_ for _ in ()).throw(RuntimeError(msg)),
                             "t", sleep=sleeps.append)
    assert sleeps == []


def test_too_many_clients_counts_as_exhaustion():
    assert dbc._is_slot_exhaustion(RuntimeError("FATAL: sorry, too many clients already"))


def test_every_connect_path_goes_through_the_retry():
    src = (dbc.__file__ and open(dbc.__file__).read())
    assert "_with_slot_retry(lambda: psycopg2.connect(dsn)" in src
    assert "_with_slot_retry(_pools[dsn].getconn" in src
    assert "_with_slot_retry(\n            lambda: pg_pool.ThreadedConnectionPool(" in src


def test_cloud_jobs_cap_their_pool():
    from pathlib import Path
    infra = (Path(dbc.__file__).resolve().parents[1] / "infra" / "gcp" / "__main__.py").read_text()
    assert 'JOB_DB_POOL_MAX = "2"' in infra
    assert infra.count("_job_pool_env(),") == 2, "agent jobs AND script jobs"


def test_no_two_script_jobs_share_a_start_minute():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(dbc.__file__).resolve().parents[1] / "infra" / "gcp"))
    import gcp_joblist
    crons = [c for _n, _a, _m, _t, c in gcp_joblist.SCRIPT_JOBS if c]
    daily = [c for c in crons if c.split()[2:] == ["*", "*", "*"]]
    assert len(daily) == len(set(daily)), daily
