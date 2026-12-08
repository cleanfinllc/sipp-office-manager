"""Agent wrapper for Bank Statement Downloader."""
import re

from core.script_flags import norm

from .base_agent import BaseAgent, InvalidParams


class BankDownloaderAgent(BaseAgent):
    key = "bank_downloader"
    name = "Bank Statement Downloader"

    def build_args(self, params: dict) -> list[str]:
        """Flags are DERIVED from run-monthly.py's argparse (--bank,
        --start-date, --end-date, --account, --staging, --download-only,
        --rename-only, --no-email, --dry-run).

        The one explicit mapping: ``--month`` is the house convention
        (``YYYY-MM``, as ppa_invoicing and cash_management use), but
        ``run-monthly.py`` takes ``MM-YYYY`` — so it is validated and mapped to
        ``--start-date``. ``parse_month_range`` splits on ``-`` with no range
        check: ``"2026-07"`` would silently parse as month 2026.
        """
        params = dict(params or {})
        month = None
        for k in [k for k in params if norm(k) == "month"]:
            month = params.pop(k)
        args = self.forward_known_flags(params)
        if month and "--start-date" not in args:
            m = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", str(month).strip())
            if not m:
                raise InvalidParams(f"--month must be YYYY-MM, got {month!r}")
            args += ["--start-date", f"{m.group(2)}-{m.group(1)}"]
        return args

    def validate_environment(self):
        ok, msg = super().validate_environment()
        if not ok:
            return ok, msg
        try:
            import importlib
            importlib.import_module("playwright")
        except ImportError:
            return False, (
                "Playwright not installed. Run: "
                "pip install playwright --break-system-packages && "
                "playwright install chromium"
            )
        return True, "OK"
