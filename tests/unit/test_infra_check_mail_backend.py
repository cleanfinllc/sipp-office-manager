"""The mail health check follows the backend switch.

`tenant.json -> mail_provider` is supposed to change the whole deployment's mail
backend. The infra check was the last pathway that ignored it: `_check_gmail_token`
probed Gmail tokens unconditionally, so an office365 deployment would health-check
four `credentials/token-*.json` files that do not exist, report those checks as
failing, and — because all four are in `CRITICAL_CHECKS` — turn the run RED and
block every agent behind it via `Supervisor.can_proceed`, while its actual mail
backend was working perfectly.

A health check measuring a backend the deployment does not use is worse than no
check: it is confident and wrong in the direction that stops work.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py"


@pytest.fixture(scope="module")
def infra():
    spec = importlib.util.spec_from_file_location("_infra_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gmail_backend_probes_the_gmail_token(infra, monkeypatch):
    seen = {}
    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "gmail")
    monkeypatch.setattr(infra, "_check_gmail_token",
                        lambda token_file: seen.setdefault("token", token_file))
    infra.check_gmail_ap()
    assert seen["token"] == "token-ap.json"


def test_office365_backend_probes_the_graph_mailbox(infra, monkeypatch):
    seen = {}
    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "office365")
    monkeypatch.setattr(infra, "_check_gmail_token",
                        lambda token_file: pytest.fail(
                            f"probed Gmail token {token_file} on an office365 tenant"))
    monkeypatch.setattr(infra, "_check_graph_mailbox",
                        lambda purpose: seen.setdefault("purpose", purpose))
    infra.check_gmail_ap()
    assert seen["purpose"] == "ap"


@pytest.mark.parametrize("fn_name,purpose", [
    ("check_gmail_om", "om"), ("check_gmail_ar", "ar"),
    ("check_gmail_ap", "ap"), ("check_gmail_inv", "invoicing"),
])
def test_every_mail_check_is_named_by_purpose(infra, monkeypatch, fn_name, purpose):
    """The check identifies a FLOW, not a token file. The token path is one
    backend's way of addressing a mailbox and the factory owns that mapping."""
    seen = {}
    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "office365")
    monkeypatch.setattr(infra, "_check_graph_mailbox",
                        lambda p: seen.setdefault("purpose", p))
    getattr(infra, fn_name)()
    assert seen["purpose"] == purpose


def test_office365_with_no_resolvable_mailbox_fails_loudly(infra, monkeypatch):
    """An app-only Graph token has no `/me`, so an unresolved mailbox cannot
    degrade to 'the default one' — there isn't one. It must raise, which the
    check table turns into a red status rather than a silent pass."""
    from core.providers.mail import factory

    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "office365")
    monkeypatch.setattr(factory, "mail_mailbox_for", lambda purpose: "")
    with pytest.raises(RuntimeError, match="no mailbox resolves"):
        infra.check_gmail_ap()


def test_the_four_mail_checks_are_still_critical():
    """They gate `Supervisor.can_proceed`. Making the probe backend-aware must
    not quietly demote mail from critical."""
    from core.infra_checks import CRITICAL_CHECKS
    assert {"gmail_om", "gmail_ar", "gmail_ap", "gmail_invoicing"} <= CRITICAL_CHECKS


def test_the_check_keys_survive_the_rename(infra):
    """Display names moved from "Gmail — …" to "Mail — …" because the probe is
    no longer Gmail-specific, but the KEYS are the stable identity that the
    dashboard's remediation hints and every historical run record use. Renaming
    them would orphan that history to fix a cosmetic mismatch."""
    by_key = {row[0]: row[1] for row in infra.CHECKS}
    for key in ("gmail_om", "gmail_ar", "gmail_ap", "gmail_invoicing"):
        assert key in by_key, f"{key} disappeared — history and hints key on it"
        assert by_key[key].startswith("Mail — "), by_key[key]
