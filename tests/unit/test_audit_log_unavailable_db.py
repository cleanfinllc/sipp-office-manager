"""Pins how the best-effort audit writers report a failed write.

Both `log_ae_query` and `log_llm_audit` document "Never raises" — a broken
audit write must not take down the query it is recording. Both logged EVERY
failure with `logger.exception`, so the routine case (a workstation with no
database up) printed a full ERROR traceback in the middle of an otherwise
successful run and read as a failure. Observed 2026-08-22: a host shell that
had sourced the compose env file (`DB_HOST=postgres`, resolvable only on the
compose network) produced a psycopg2 traceback under a correct AE answer.

The fix must cut both ways, which is what these tests hold:
  * database unavailable  → one-line WARNING, no traceback
  * anything else         → ERROR with the traceback, because a bad column or
                            schema drift is a defect, not an environment.
"""

import pytest

from core import ae_query_log, llm_audit
from db.connection import is_unavailable_error

# Asserting on the module's logger directly, rather than stdlib `caplog` or
# structlog's capture_logs(). Both of those are order-dependent here:
# configure_logging() sets cache_logger_on_first_use=True, so once any earlier
# test has emitted through one of these module-level loggers it is bound and
# neither capture can intercept it — the first version of this file passed in
# isolation and failed in the full suite for exactly that reason.


class _RecordingLogger:
    """Records which severity method the code chose."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def _record(self, level):
        def _fn(msg, *args, **kwargs):
            self.calls.append((level, str(msg)))
        return _fn

    def __getattr__(self, name):
        return self._record(name)

    @property
    def levels(self):
        return [level for level, _ in self.calls]


@pytest.fixture()
def ae_logger(monkeypatch):
    rec = _RecordingLogger()
    monkeypatch.setattr(ae_query_log, "logger", rec)
    return rec


@pytest.fixture()
def llm_logger(monkeypatch):
    rec = _RecordingLogger()
    monkeypatch.setattr(llm_audit, "logger", rec)
    return rec


class _Boom:
    """Stands in for get_connection, raising on context entry."""

    def __init__(self, exc):
        self._exc = exc

    def __call__(self, *a, **k):
        raise self._exc


UNAVAILABLE = RuntimeError("SQLite database not found: /x/office_manager_db.db")
REAL_DEFECT = RuntimeError('column "answr" of relation "ae_query_log" does not exist')


# ── the predicate itself ──────────────────────────────────────────────────────

def test_sqlite_missing_is_unavailable():
    assert is_unavailable_error(UNAVAILABLE)


def test_operational_error_is_unavailable():
    psycopg2 = pytest.importorskip("psycopg2")
    assert is_unavailable_error(
        psycopg2.OperationalError('could not translate host name "postgres"'))


def test_a_broken_statement_is_not_unavailable():
    """The half that matters: silencing this would hide schema drift."""
    assert not is_unavailable_error(REAL_DEFECT)
    psycopg2 = pytest.importorskip("psycopg2")
    assert not is_unavailable_error(psycopg2.ProgrammingError("syntax error"))


def test_programming_error_is_not_swallowed_by_the_operational_check():
    """psycopg2's exception tree puts several classes under DatabaseError; the
    predicate must not match a supertype and quietly cover them all."""
    psycopg2 = pytest.importorskip("psycopg2")
    for cls in (psycopg2.ProgrammingError, psycopg2.IntegrityError,
                psycopg2.DataError, psycopg2.InternalError):
        assert not is_unavailable_error(cls("boom")), cls.__name__


# ── log_ae_query ──────────────────────────────────────────────────────────────

def _call_ae():
    return ae_query_log.log_ae_query(
        question="q", answer="a", tool_trace=[], allowed_llcs=None,
        model="m", source="cli", duration_ms=1,
    )


def test_ae_query_log_is_quiet_when_the_db_is_down(monkeypatch, ae_logger):
    monkeypatch.setattr(ae_query_log, "get_connection", _Boom(UNAVAILABLE))

    assert _call_ae() is None

    assert "warning" in ae_logger.levels
    # `exception` is what emits ERROR + a traceback; it must not be used here.
    assert "exception" not in ae_logger.levels
    assert "error" not in ae_logger.levels


def test_ae_query_log_stays_loud_for_a_real_defect(monkeypatch, ae_logger):
    monkeypatch.setattr(ae_query_log, "get_connection", _Boom(REAL_DEFECT))

    assert _call_ae() is None

    assert "exception" in ae_logger.levels, (
        "a broken audit write must keep its ERROR + traceback")


def test_ae_query_log_never_raises_either_way(monkeypatch):
    for exc in (UNAVAILABLE, REAL_DEFECT, ValueError("odd")):
        monkeypatch.setattr(ae_query_log, "get_connection", _Boom(exc))
        assert _call_ae() is None


# ── log_llm_audit — same policy, second writer ────────────────────────────────

def _call_llm():
    # run_id is required — without it the writer returns before touching the DB
    # and the handler under test never runs.
    return llm_audit.log_llm_audit(
        call_site="test", model="m", prompt="p", response="r", latency_ms=1,
        run_id=1,
    )


def test_llm_audit_is_quiet_when_the_db_is_down(monkeypatch, llm_logger):
    monkeypatch.setattr(llm_audit, "get_connection", _Boom(UNAVAILABLE))

    assert _call_llm() is None

    assert "warning" in llm_logger.levels
    assert "exception" not in llm_logger.levels


def test_llm_audit_stays_loud_for_a_real_defect(monkeypatch, llm_logger):
    monkeypatch.setattr(llm_audit, "get_connection", _Boom(REAL_DEFECT))

    assert _call_llm() is None

    assert "exception" in llm_logger.levels


def test_both_writers_use_the_shared_predicate():
    """One definition — the two audit writers had already drifted into
    identical private copies of the same handler once."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for rel in ("core/ae_query_log.py", "core/llm_audit.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "is_unavailable_error" in text, rel
        assert "logger.exception" in text, f"{rel} must keep the loud path"
