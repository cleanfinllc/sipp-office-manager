"""Agent wrapper for O&M Manager — daily operations pipeline."""
from core.script_flags import norm

from .base_agent import BaseAgent

# Routing keys select WHICH script runs; they are not flags of the script they
# select (``--weekly-report`` is not an argument of run-weekly-report.py), so
# they are removed before the remaining params are forwarded. Order matters:
# the first truthy key wins. ``--dispatch-incident`` is both the route and a
# real flag of 3-dispatch.py, so it is kept.
_ROUTES = (
    ("weekly-report", "run-weekly-report.py", True),
    ("dispatch-incident", "3-dispatch.py", False),
    ("vendor-correspondence", "7-vendor-correspondence.py", True),
    ("monitor-threads", "4-monitor-threads.py", True),
)


class OMManagerAgent(BaseAgent):
    key = "om_manager"
    name = "O&M Manager"

    def build_args(self, params: dict) -> list[str]:
        """Route to one of the O&M scripts, then forward the flags THAT script
        defines (``forward_known_flags`` — derived from its argparse).

        Default (run-om-manager.py): ``--step N``, ``--dry-run``, ``--no-email``.
        ``--weekly-report``            -> run-weekly-report.py (--send,
                                          --skip-qbo, --skip-invoice-scan, ...)
        ``--dispatch-incident ID``     -> 3-dispatch.py (single id or "32,33")
        ``--vendor-correspondence``    -> 7-vendor-correspondence.py (--days,
                                          --no-label, --dry-run); the runner
                                          hands its extra args to EVERY step
                                          and 1-parse would reject --days
        ``--monitor-threads``          -> 4-monitor-threads.py
        """
        params = dict(params or {})
        self._script_override = None   # reset every call

        def truthy(v):
            return v not in (None, False, "", "false", "False", "0")

        for route, script, drop_key in _ROUTES:
            hit = [k for k, v in params.items() if norm(k) == route and truthy(v)]
            if not hit:
                continue
            self._script_override = self.project_path / "scripts" / script
            if drop_key:
                params = {k: v for k, v in params.items() if norm(k) != route}
            break
        return self.forward_known_flags(
            params, self._script_override or self.script_path)

    def _resolve_script(self):
        """Use the sub-step script build_args selected, if any.

        This used to be a full copy of BaseAgent.run(). The copy is why the
        override existed at all, and why it had to be found by hand when the
        dry-run passthrough landed in the base — it reimplemented validation
        and dispatch just to change one path.
        """
        return self._script_override or self.script_path
