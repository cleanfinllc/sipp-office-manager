"""Trace-id propagation (Phase 0c of the autonomous harness spec).

Cloud Run request logs carry ``X-Cloud-Trace-Context``; ``_bind_cloud_trace``
binds ``logging.googleapis.com/trace`` + ``spanId`` into structlog contextvars
so Cloud Logging joins every app log line to the request-log entry that caused
it. The autonomous harness's ``telemetry.py correlate`` depends on that join.
"""
from __future__ import annotations

import builtins

import structlog

from core.logging_config import _bind_cloud_trace


def _ctx() -> None:
    structlog.contextvars.clear_contextvars()


def test_binds_trace_and_span_from_cloud_trace_context():
    _ctx()
    _bind_cloud_trace("105445aa7843bc8bf206b12000100000/1234567890123456;o=1")
    ctx = structlog.contextvars.get_contextvars()
    # tenant_project_id is resolved from config at call time — never hardcode a
    # project literal (the suite must stay valid against the sanitised template).
    assert "logging.googleapis.com/trace" in ctx
    assert ctx["logging.googleapis.com/trace"].startswith("projects/")
    assert ctx["logging.googleapis.com/trace"].endswith(
        "/traces/105445aa7843bc8bf206b12000100000"
    )
    assert ctx["logging.googleapis.com/spanId"] == "1234567890123456"


def test_no_op_without_header():
    _ctx()
    _bind_cloud_trace(None)
    assert structlog.contextvars.get_contextvars() == {}


def test_no_op_with_malformed_header():
    _ctx()
    _bind_cloud_trace("not-a-cloud-trace-context")
    assert structlog.contextvars.get_contextvars() == {}


def test_no_op_when_project_id_unresolvable(monkeypatch):
    """If the tenant config cannot be imported, the binding is skipped rather
    than raising — logging must never crash on a missing header/project."""

    real_import = builtins.__import__

    def _broken_import(name, *a, **k):
        if name == "core.config_loader":
            raise ImportError("no tenant config here")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _broken_import)
    _ctx()
    _bind_cloud_trace("105445aa7843bc8bf206b12000100000/1234567890123456;o=1")
    assert structlog.contextvars.get_contextvars() == {}
