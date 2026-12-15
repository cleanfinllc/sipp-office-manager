"""System job status — persisted to office_manager_db.system_job_status.

Written by the warehouse rebuild and RAG index jobs; read by the dashboard
/api/system/jobs endpoint to show last-run cards on the Overview tab.

Cloud Run jobs run under a service account with full Cloud SQL access but only
read-only GCS, so Cloud SQL (not GCS) is the durable status store.
"""
from __future__ import annotations

import json
import structlog
from datetime import datetime
from typing import Any

logger = structlog.get_logger(__name__)

def write_status(job_name: str, status: str, metadata: dict[str, Any] | None = None) -> None:
    """Upsert a job's last-run status. Non-blocking — never raises to the caller."""
    try:
        from db.connection import get_connection
        conn = get_connection("office_manager")
        try:
            conn.execute(
                """INSERT INTO system_job_status (job_name, last_run, status, metadata)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (job_name) DO UPDATE
                     SET last_run = EXCLUDED.last_run,
                         status   = EXCLUDED.status,
                         metadata = EXCLUDED.metadata""",
                (job_name, datetime.now(), status, json.dumps(metadata or {})),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("write_status(%s) failed: %s", job_name, exc)

def read_status(job_name: str) -> dict[str, Any] | None:
    """Return {last_run, status, **metadata} for a job, or None if never run."""
    try:
        from db.connection import get_connection
        conn = get_connection("office_manager")
        try:
            row = conn.execute(
                "SELECT last_run, status, metadata FROM system_job_status WHERE job_name = %s",
                (job_name,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        meta = row["metadata"]
        if not isinstance(meta, dict):
            meta = json.loads(meta or "{}")
        last_run = row["last_run"]
        return {
            "last_run": last_run.isoformat() if hasattr(last_run, "isoformat") else last_run,
            "status": row["status"],
            **meta,
        }
    except Exception as exc:
        logger.warning("read_status(%s) failed: %s", job_name, exc)
        return None


def read_all_status() -> dict[str, dict[str, Any]]:
    """Every tracked job's status, keyed by job name.

    The dashboard used to ask for two jobs by name, so a job whose status had
    stopped updating (kpi_compute, oem_sync) was invisible there.
    """
    try:
        from db.connection import get_connection
        conn = get_connection("office_manager")
        try:
            rows = conn.execute(
                "SELECT job_name, last_run, status, metadata FROM system_job_status "
                "ORDER BY job_name").fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("read_all_status failed: %s", exc)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        meta = row["metadata"]
        if not isinstance(meta, dict):
            try:
                meta = json.loads(meta or "{}")
            except ValueError:
                meta = {}
        last_run = row["last_run"]
        out[row["job_name"]] = {
            "last_run": last_run.isoformat() if hasattr(last_run, "isoformat") else last_run,
            "status": row["status"], **meta}
    return out
