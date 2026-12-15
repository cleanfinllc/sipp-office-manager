"""S4 — recipient allowlist for `send_message` (kimi-k3 finding C3).

``send`` is the *internal* transport: everything it sends goes to a
configured admin/notification address. That was previously convention — only
the subject prefix was structural — so a future (or LLM-influenced) call
site could send to an arbitrary recipient unguarded. This module makes the
invariant structural: `assert_recipient_allowed()` is called inside both
MailProviders' `send_message` and refuses any recipient that is not in the
allowlist. `create_draft` stays unrestricted — drafts are the vendor path and
are reviewed by a human before any send.

The allowlist is resolved lazily from config (so tests can override via
`SIPP_MAIL_ALLOWLIST`) using the same local-first resolution as
`core/config_loader` / `core/google_delegation.py::mailbox_for_purpose`:

  - company-profile.json: admin_email, notification_email, report_email, summary_to
  - tenant.json:          admin_email, notification_email, report_email, summary_to,
                          and purpose mailboxes (mail_mailboxes / gmail_delegated_users)
  - module configs:       ap-config.json notifications.summary_to,
                          om-config.json email.weekly_report_recipient,
                          cash bank-config report_email
  - env override:         SIPP_MAIL_ALLOWLIST (comma-separated, lowercased)
                          — used by tests and as an explicit deployment knob

Missing config fails CLOSED: an empty allowlist means every send_message
raises, which is the honest behavior for a platform with no configured
admin address.
"""
from __future__ import annotations

import json
import os

from core.config_loader import get_config, module_config_path

_MATCH_KEYS = ("admin_email", "notification_email", "report_email", "summary_to")


def _collect(cfg: dict | None, *keys: str) -> set[str]:
    out: set[str] = set()
    for key in keys:
        v = (cfg or {}).get(key)
        if isinstance(v, str) and v.strip():
            out.add(v.strip().lower())
    return out


def _collect_mailboxes(cfg: dict | None) -> set[str]:
    out: set[str] = set()
    for container in ("mail_mailboxes", "gmail_delegated_users"):
        m = (cfg or {}).get(container)
        if isinstance(m, dict):
            for v in m.values():
                if isinstance(v, str) and v.strip():
                    out.add(v.strip().lower())
    return out


def resolve_mail_allowlist() -> set[str]:
    """All admin/notification addresses legitimate `send_message` targets."""
    out: set[str] = set()
    try:
        company = get_config("company-profile") or {}
        tenant = get_config("tenant") or {}
        out |= _collect(company, *_MATCH_KEYS)
        out |= _collect(tenant, *_MATCH_KEYS)
        out |= _collect_mailboxes(tenant)
    except Exception:
        pass

    # Module-level notification recipients (best-effort; every one resolves to
    # an admin/notification address in this repo's deployments). Read via
    # module_config_path so the gitignored config/local/ copy wins.
    try:
        for module, name, paths in (
            ("ap-checker", "ap-config.json", ("notifications",)),
            ("om-manager", "om-config.json", ("email",)),
            ("cash-management", "bank-config.json", ("",)),
        ):
            p = module_config_path(module, name)
            if not p.exists():
                continue
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            for container in paths:
                sec = data.get(container) if container else data
                out |= _collect(sec, *_MATCH_KEYS)
                out |= _collect(sec, "weekly_report_recipient")
    except Exception:
        pass

    extra = os.environ.get("SIPP_MAIL_ALLOWLIST", "")
    for v in extra.split(","):
        if v.strip():
            out.add(v.strip().lower())
    return out


def internal_report_to(profile: dict | None = None) -> str:
    """Where internal SIPP reports and admin notices go.

    company-profile ``notification_email``, else ``admin_email``. The two are
    different on purpose: ``admin_email`` is an IDENTITY (the delegated
    mailbox fallback, the bootstrap admin), ``notification_email`` is a
    DESTINATION and may be a shared group (Acme: the operations@ group, so
    either operator can act on a quote approval). A sender that hard-wires
    ``admin_email`` as its recipient ignores that choice.
    """
    if profile is None:
        profile = get_config("company-profile") or {}
    for key in ("notification_email", "admin_email"):
        v = str(profile.get(key) or "").strip()
        if v and "CHANGE_ME" not in v:
            return v
    return ""


def internal_report_greeting(profile: dict | None = None) -> str:
    """Who an internal notice addresses: ``notification_name``, else ``admin_name``."""
    if profile is None:
        profile = get_config("company-profile") or {}
    for key in ("notification_name", "admin_name"):
        v = str(profile.get(key) or "").strip()
        if v and "CHANGE_ME" not in v:
            return v
    return ""


def assert_recipient_allowed(to: str | list[str]) -> None:
    """Raise ValueError if any recipient is not a configured admin/notification address."""
    allowlist = resolve_mail_allowlist()
    recipients = [to] if isinstance(to, str) else list(to or [])
    denied = [r for r in recipients if str(r).strip().lower() not in allowlist]
    if denied:
        raise ValueError(
            "Refusing send_message to non-admin recipient(s): "
            + ", ".join(denied)
            + " — send is internal-only; vendor mail must go through create_draft."
        )
