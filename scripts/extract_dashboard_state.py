#!/usr/bin/env python3
"""A1 extraction helper — creates dashboard/state.py from dashboard/app.py.

Pure mechanical move: every top-level statement in app.py whose name is in
the MOVE set is copied VERBATIM (via ast.get_source_segment) into state.py,
in original order. app.py is then rewritten to remove those statements and
re-import them from dashboard.state (which automatically re-exports them as
module attributes, so `from dashboard.app import X` keeps working).

KNOWN LIMITATIONS (hand-fixed after the initial run, before re-running):
  - the `with open(CONFIG_PATH)` / `with open(_LLM_CFG_PATH)` blocks load
    CONFIG/_LLM_CFG and are NOT captured (With statements); move them into
    state.py by hand if you regenerate.
  - state.py needs `import structlog` and `import threading` added by hand.

Run once from the repo root. Not part of the shipped code.
"""
import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"

MOVE = {
    "ROOT", "_VENDOR_MAP_LOCAL", "_VENDOR_MAP_LEGACY", "VENDOR_MAP_PATH",
    "request", "_parse_dt", "logger",
    "CONFIG_PATH", "CONFIG", "_LLM_CFG_PATH", "_LLM_CFG", "SPLASH_DURATION_MS",
    "history", "VERSION", "DASHBOARD_START", "SERVICE_STARTS_PATH",
    "_PF_ROLE_NAMES", "AGENT_RUN_CONFIGS", "_RUNNABLE_AGENTS",
    "_DEFAULT_PORTFOLIO",
    "_CLOUD_RUN_JOB_NAMES", "_JOB_MODULE_OVERRIDES", "_SEED_PROMPTS",
    "_flags_to_cli_args", "_stream_local", "_trigger_cloud_run_job",
    "_triage_cache_lock", "_triage_cache", "_TRIAGE_CACHE_TTL",
    "_invalidate_triage_cache", "_derive_vendor_from_sender",
    "_get_ap_inbox_root", "_IAP_JWT_AUDIENCE", "_IAP_CERTS_URL", "_UNSET",
    "_verified_iap_email", "_iap_actor",
}


def stmt_names(stmt):
    names = set()
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        names.add(stmt.name)
    elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        for t in targets:
            if isinstance(t, ast.Name):
                names.add(t.id)
            elif isinstance(t, (ast.Tuple, ast.List)):
                for e in t.elts:
                    if isinstance(e, ast.Name):
                        names.add(e.id)
    return names


src = APP.read_text(encoding="utf-8")
tree = ast.parse(src)

moved = []
remaining = []
for stmt in tree.body:
    names = stmt_names(stmt)
    if names & MOVE:
        moved.append((stmt.lineno, stmt.end_lineno, ast.get_source_segment(src, stmt), sorted(names)))
    else:
        remaining.append(stmt)

header = '''"""dashboard/state.py — shared dashboard state extracted from dashboard/app.py (A1).

Extracted so ``dashboard/blueprints/*`` import shared state from THIS module
instead of ``dashboard.app`` — app.py at the bottom imports the blueprints,
which previously made ``from dashboard.app import X`` inside a blueprint a
circular import (forcing the ``_run_history``/``request`` alias workarounds).
This module imports nothing from dashboard.*, so both sides can import it
without a cycle. dashboard/app.py re-imports these names, which keeps
``from dashboard.app import X`` working for any external callers.

Run ``python scripts/extract_dashboard_state.py`` (dev-only, not shipped) to
regenerate this file from dashboard/app.py after adding shared state.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from flask import g, request as flask_request

from core.config_loader import config_path as _config_path, get_config, tenant_project_id
from core.logging_config import configure_logging, strip_ansi
from core.run_history import RunHistory
from db.connection import get_connection

configure_logging()
'''

body = []
for start, end, seg, names in moved:
    body.append(f"# ── moved from dashboard/app.py (A1): {', '.join(names)} ──\n{seg}\n")

out = header + "\n".join(body)
Path("dashboard/state.py").write_text(out, encoding="utf-8")
print(f"state.py written: {len(moved)} blocks moved, {len(body)} sections")

# Rewrite app.py: drop the moved statement ranges, then insert the import.
lines = src.splitlines(keepends=True)
drop = set()
for start, end, _seg, _names in moved:
    for n in range(start, end + 1):
        drop.add(n)

new_lines = [l for i, l in enumerate(lines, 1) if i not in drop]
new_src = "".join(new_lines)
# Insert the state import right after the existing db.connection import line.
marker = "from db.connection import get_connection, shutdown_pool\n"
assert marker in new_src, "marker line not found"
new_src = new_src.replace(
    marker,
    marker
    + "\n# A1: shared dashboard state lives in dashboard.state (blueprints import it\n"
    + "# from there; this re-import also re-exports the names for any external caller).\n"
    + "from dashboard.state import (\n"
    + "    AGENT_RUN_CONFIGS,\n    CONFIG,\n    CONFIG_PATH,\n    DASHBOARD_START,\n    ROOT,\n"
    + "    SERVICE_STARTS_PATH,\n    SPLASH_DURATION_MS,\n    VENDOR_MAP_PATH,\n    VERSION,\n"
    + "    _CLOUD_RUN_JOB_NAMES,\n    _IAP_CERTS_URL,\n    _IAP_JWT_AUDIENCE,\n"
    + "    _JOB_MODULE_OVERRIDES,\n    _LLM_CFG,\n    _PF_ROLE_NAMES,\n    _RUNNABLE_AGENTS,\n"
    + "    _SEED_PROMPTS,\n    _TRIAGE_CACHE_TTL,\n    _UNSET,\n"
    + "    _derive_vendor_from_sender,\n    _flags_to_cli_args,\n"
    + "    _get_ap_inbox_root,\n    _iap_actor,\n    _invalidate_triage_cache,\n"
    + "    _parse_dt,\n    _stream_local,\n    _trigger_cloud_run_job,\n"
    + "    _triage_cache,\n    _triage_cache_lock,\n    _verified_iap_email,\n"
    + "    history,\n    logger,\n    request,\n)\n",
    1,
)
APP.write_text(new_src, encoding="utf-8")
print("app.py rewritten: removed moved blocks, inserted state import")
