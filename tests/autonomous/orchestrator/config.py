"""Orchestrator configuration.

Two caps, deliberately separate, each defined exactly once:

``MAX_LOOP``   — attempts on ONE component inside a single pass.
``MAX_LOOPS``  — passes over the WHOLE corpus before the session gives up on
                 converging. A component can look green in isolation and still
                 be broken by another component's remediation, so convergence
                 is a property of the corpus, not of any one scenario.
"""

from __future__ import annotations

# ── Attempt/loop limits ──────────────────────────────────────────────────────
MAX_LOOP = 3   # max attempts per component within one pass
MAX_LOOPS = 3  # max full-corpus passes before the session stops trying to converge

# ── IAP token refresh ───────────────────────────────────────────────────────
IAP_REFRESH_THRESHOLD_SECONDS = 300  # re-mint if less than 5 min remain

# ── Default CLI values ──────────────────────────────────────────────────────
DEFAULT_PHASE = "0,2"
from tests.target import default_stack as _default_stack

DEFAULT_STACK = _default_stack()  # PULUMI_STACK, else tenant.json tenant_id

# ── Splash / timing ─────────────────────────────────────────────────────────
DEFAULT_SPLASH_MS = 5000

# ── Telemetry defaults ──────────────────────────────────────────────────────
TELEMETRY_LIMIT = 2000
TELEMETRY_WINDOW = "30m"

# ── Liveness (watchdog + heartbeat) ─────────────────────────────────────────
# The 2026-08-19 session sat on the login page for 2.6 hours reporting
# telemetry yellows, and the F-2 hang before it was found by a human reading
# a stalled log. A long-running loop must make its own liveness visible and
# self-terminate when it stops progressing — silence is never a valid state.
HEARTBEAT_SECONDS = 60          # progress line cadence
WATCHDOG_STALL_SECONDS = 900    # no attempt completing for this long → loud error
WATCHDOG_KILL_SECONDS = 1800    # ... for this long → exit(3): stalled, not finished
PASS_BUDGET_SECONDS = 5400      # one corpus pass may not exceed 90 minutes