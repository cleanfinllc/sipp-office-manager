#!/usr/bin/env python3
"""
Warehouse Rebuild — rebuild the Cloud SQL data warehouse.

Usage:
    python scripts/run_warehouse.py

Reuses the same WarehouseBuilder.build() call as cmd_warehouse in
office_manager.py.  Writes status to system_job_status via
core.job_status.write_status so the dashboard can display last-run info.
"""
from __future__ import annotations

import structlog
import sys
import time
from pathlib import Path

logger = structlog.get_logger(__name__)

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

def main():
    logger.info("Starting warehouse rebuild...")

    try:
        from core.warehouse_builder import WarehouseBuilder
    except ImportError as exc:
        logger.error("Cannot import WarehouseBuilder: %s", exc)
        sys.exit(1)

    builder = WarehouseBuilder()
    t0 = time.time()

    try:
        report = builder.build()
    except Exception as exc:
        elapsed = time.time() - t0
        logger.error("Warehouse build failed after %.1fs: %s", elapsed, exc)
        try:
            from core.job_status import write_status
            write_status("warehouse", "error", {
                "error": str(exc),
                "duration_secs": round(elapsed, 1),
            })
        except Exception:
            pass
        sys.exit(1)

    elapsed = time.time() - t0
    errors = report.get("errors", [])

    for table, count in report.get("tables", {}).items():
        logger.info("  ✅  %-28s %5d rows", table, count)
    for err in errors:
        logger.error("  ❌  %s", err)

    logger.info("Warehouse rebuilt in %.1fs (%d tables, %d errors)",
                elapsed, len(report.get("tables", {})), len(errors))

    # Persist last-run status to office_manager_db (read by dashboard)
    try:
        from core.job_status import write_status
        write_status("warehouse", "ok" if not errors else "error", {
            "tables": report.get("tables", {}),
            "duration_secs": round(elapsed, 1),
            "errors": len(errors),
            "total_rows": sum(report.get("tables", {}).values()),
        })
        logger.info("Warehouse status persisted to system_job_status")
    except Exception as exc:
        logger.warning("Could not persist warehouse status: %s", exc)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()