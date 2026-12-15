"""
Unit-test fixtures — no external services required.
All DB and LLM calls are mocked at the fixture level.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

@pytest.fixture(autouse=True)
def _no_db_host(monkeypatch):
    """Unit tests run against the no-DB_HOST fallback path.

    Scoped per-test on purpose: popping DB_HOST at import time took effect
    during collection and left it unset for the whole session, so every
    integration test that ran afterwards fell back to SQLite and failed.
    monkeypatch restores the original value after each test.
    """
    monkeypatch.delenv("DB_HOST", raising=False)


@pytest.fixture(autouse=True)
def _mail_allowlist_synthetic_addresses(monkeypatch):
    """S4: unit tests send to synthetic addresses; allowlist them wholesale so
    the structural send_message guard doesn't reject test fixtures. The
    S4-specific tests (test_mail_provider_draft_never_sends) override this
    with their own allowlist where the guard itself is under test.
    """
    monkeypatch.setenv(
        "SIPP_MAIL_ALLOWLIST",
        "a@b.com, a@x.com, b@x.com, c@d.com, c@x.com, x@y.com, z@w.com, "
        "ap.test@example.com, om@example.com, reports@example.com, "
        "sender@x.com, v@vendor.com, drive-user-a@b.com, admin@example.com",
    )


@pytest.fixture()
def mock_llm():
    """LLMClient stub that reports available and returns canned responses."""
    llm = MagicMock()
    llm.is_available.return_value = True
    llm.classify_intent.return_value = "ar_checker"
    llm.generate_text.return_value = "mocked text response"
    llm.generate_json.return_value = {"result": "ok"}
    llm.save_routing_example.return_value = None
    return llm


@pytest.fixture()
def unavailable_llm():
    """LLMClient stub that is always unavailable (triggers keyword fallback)."""
    llm = MagicMock()
    llm.is_available.return_value = False
    return llm


@pytest.fixture()
def minimal_agent_config():
    """Minimal office-config.json agent registry for Router tests."""
    return {
        "ar_checker":    {"name": "AR Checker",    "schedule": {"day_of_week": "tuesday", "hour": 8}},
        "ap_checker":    {"name": "AP Checker",    "schedule": {"day_of_week": "monday",  "hour": 8}},
        "om_manager":    {"name": "O&M Manager",   "schedule": {"daily": True, "hour": 7}},
        "ppa_invoicing": {"name": "PPA Invoicing", "schedule": {"day_of_month": 2, "hour": 9}},
        "entity_calendar":{"name": "Entity Calendar","schedule": {"daily": True, "hour": 6}},
        "infra_check":   {"name": "Infra Check",   "schedule": {"daily": True, "hour": 7}},
        "bank_downloader":{"name": "Bank Downloader","schedule": {"day_of_month": 10, "hour": 8}},
        "cash_management":{"name": "Cash Management","schedule": {"day_of_month": 25, "hour": 9}},
    }


# ── bank-downloader: load the script against the TRACKED sanitized config ────
#
# download-statements.py json.load()s bank-config.json at import, resolved via
# module_config_path -> config/local/modules/bank-downloader/bank-config.json,
# which is gitignored tenant data with no tracked fallback. Every bank test
# therefore errored at collection on a clean clone, and the ones that ran here
# took whichever code path the tenant's own flags happened to select. The
# loader below execs the script with that one lookup redirected to
# modules/bank-downloader/bank-config.example.json (CHANGE_ME values, every key
# the script reads), so the bank suites are deterministic and clone-independent.

BANK_CONFIG_EXAMPLE = ROOT / "modules" / "bank-downloader" / "bank-config.example.json"
DOWNLOAD_STATEMENTS = ROOT / "modules" / "bank-downloader" / "scripts" / "download-statements.py"


@pytest.fixture(scope="session")
def download_statements_loader():
    """Callable: ``loader("<unique module name>")`` -> the executed module.

    Each test file passes its own module name (the fixtures are module-scoped
    and monkeypatch the module they get back), exactly as they did before.
    """
    import importlib.util
    from core import config_loader

    def _load(module_name: str):
        real = config_loader.module_config_path

        def _redirect(module: str, filename: str):
            if (module, filename) == ("bank-downloader", "bank-config.json"):
                return BANK_CONFIG_EXAMPLE
            return real(module, filename)

        for p in (str(ROOT), str(DOWNLOAD_STATEMENTS.parent)):
            if p not in sys.path:
                sys.path.insert(0, p)
        config_loader.module_config_path = _redirect
        try:
            spec = importlib.util.spec_from_file_location(module_name, DOWNLOAD_STATEMENTS)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = mod
            spec.loader.exec_module(mod)
        finally:
            config_loader.module_config_path = real
        return mod

    return _load
