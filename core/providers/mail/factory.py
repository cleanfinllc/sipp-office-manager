"""Mail provider factory — one mail backend per deployment.

Owner decision (2026-08-11, backlog W9): a deployment picks ONE mail backend.
A Google tenant runs everything on Gmail; a Microsoft 365 tenant runs
everything on Outlook. There is no per-agent split (PR #108 was closed as
superseded). The choice lives in ``config/tenant.json`` -> ``mail_provider``
and every mail pathway obeys it through this single entry point.

Per-purpose MAILBOXES still exist — invoices arrive at one address and vendor
drafts go from another, on both backends. That is a mailbox concern, not a
provider one. They resolve from ``tenant.json``:

    ``mail_mailboxes``[purpose]  ->  ``mail_mailbox``  ->  company-profile sender

mirroring ``core.google_delegation.delegated_subject``. A Microsoft 365 backend
REQUIRES a resolved mailbox: an app-only Graph token has no ``/me`` and answers
``400 /me request is only valid with delegated authentication flow``.

``purpose`` is honoured on BOTH backends, and the two backends reach the
mailbox by different routes:

  * **office365** — the mailbox address is the principal: ``/users/{upn}``.
  * **gmail** — the mailbox follows the CREDENTIAL. Under OAuth that is
    ``credentials/token-<purpose>.json``; under domain-wide delegation
    ``GmailProvider`` derives the impersonated subject from that token's
    filename (``google_delegation.purpose_from_token_name``). So resolving the
    purpose means resolving the token path, which ``mail_token_path_for`` does
    here — callers must not hand-roll it.

    That hand-rolling is exactly what went wrong the first time: this factory
    took a ``purpose`` it then ignored on the Gmail branch, so every caller
    repeated the same four-line token lookup and two of them
    (``6-vendor-reports.py``, ``scrape-incorp.py``) omitted it. With no token
    path, delegation resolved the DEFAULT subject instead of the purpose's, and
    plain OAuth fell through to ``google.auth.default()`` — silently building a
    Gmail service from ambient application-default credentials that carry no
    Gmail scope, so the failure surfaced only at the first API call.

Callers never pass a provider name. ``get_mail_provider(purpose=...)`` selects
the backend from ``tenant.json``; an unknown purpose falls back to the default
mailbox rather than silently choosing another backend.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import MailProvider

REPO_ROOT = Path(__file__).resolve().parents[3]
CREDENTIALS_DIR = REPO_ROOT / "credentials"


# Aliased names for tenant.json mail_provider values:
#   "gmail" | "google" | "outlook" | "office365" | "m365" | "graph"
_ALIASES = {
    "gmail": "gmail",
    "google": "gmail",
    "outlook": "office365",
    "office365": "office365",
    "m365": "office365",
    "graph": "office365",
}


def _tenant_config() -> dict[str, Any]:
    try:
        from core.config_loader import get_config
        return get_config("tenant") or {}
    except Exception:
        return {}


def mail_provider_name() -> str:
    """The deployment-wide mail backend: ``"gmail"`` or ``"office365"``.

    Order: ``$SIPP_MAIL_PROVIDER`` -> ``config/tenant.json -> mail_provider``
    -> ``"gmail"``. Aliases accepted at either level; an invalid value raises
    loudly at either level rather than silently degrading to the default, which
    would be indistinguishable from "not configured".

    The env override exists because ``config/`` is BIND-MOUNTED into the running
    dashboard and scheduler containers: editing ``config/local/tenant.json`` to
    try the other backend changes the behaviour of the live stack underneath
    whatever is running, and a scheduled agent firing during that window picks
    up the half-applied change. It also lets a tenant trial Outlook for one run
    without editing committed config. Same precedent as ``GMAIL_DELEGATED_USER``
    in ``core.google_delegation.mailbox_for_purpose``.
    """
    import os

    env = os.environ.get("SIPP_MAIL_PROVIDER", "").strip()
    if env:
        canonical = _ALIASES.get(env.lower())
        if canonical is None:
            raise ValueError(
                f"SIPP_MAIL_PROVIDER {env!r} is invalid; "
                f"expected one of {sorted(_ALIASES)}"
            )
        return canonical

    cfg = _tenant_config()
    raw = cfg.get("mail_provider") or "gmail"
    canonical = _ALIASES.get(str(raw).strip().lower(), None)
    if canonical is None:
        raise ValueError(
            f"tenant.json mail_provider {raw!r} is invalid; "
            f"expected one of {sorted(_ALIASES)}"
        )
    return canonical


def mail_mailbox_for(purpose: str | None) -> str:
    """Which mailbox a mail flow reads/writes, resolved from tenant.json.

    Order:
      1. ``mail_mailboxes``[purpose]     (per-purpose override)
      2. ``gmail_delegated_users``[purpose]
      3. ``mail_mailbox`` / ``gmail_delegated_user``  (single default)
      4. company-profile sender (``gmail.from_email`` -> ``admin_email``)

    Empty means "the provider's default" (Gmail ``me`` / delegated subject).

    This is ``core.google_delegation.mailbox_for_purpose`` — the same function,
    not a mirror of it. It used to be a parallel implementation reading only the
    ``mail_*`` keys, which is why ``mail_mailboxes`` was inert on the Gmail
    backend: Gmail resolved its mailbox through the delegation module's copy,
    which had never heard of those keys.
    """
    try:
        from core.google_delegation import mailbox_for_purpose
        return mailbox_for_purpose(purpose)
    except Exception:
        return ""


def mail_token_path_for(purpose: str | None,
                        fallbacks: tuple[str, ...] = (),
                        credentials_dir: Path | None = None) -> str | None:
    """Gmail's per-purpose credential file, or ``None`` if none exists.

    ``credentials/token-<purpose>.json`` -> each of ``fallbacks`` in turn ->
    ``credentials/credentials.json``. That is the lookup the retired
    ``gmail_compat.get_email_client`` performed and that every migrated caller
    was copying by hand. ``fallbacks`` exists for the one flow that borrows
    another purpose's token (cash-management falls back to ``om``) so that
    quirk stays declarative instead of forking the resolution again.

    This is load-bearing beyond "which OAuth token": under
    ``gmail_auth: "service_account"`` ``GmailProvider._get_service`` passes the
    token FILENAME through ``purpose_from_token_name`` to pick the impersonated
    mailbox, so a missing path silently reads the default mailbox instead of the
    purpose's. Returning ``None`` when nothing exists is deliberate — that is
    the "no Gmail credentials here" case, which the provider reports loudly.
    """
    creds_dir = Path(credentials_dir) if credentials_dir is not None else CREDENTIALS_DIR
    for name in (purpose, *fallbacks):
        if not name:
            continue
        token = creds_dir / f"token-{name}.json"
        if token.exists():
            return str(token)
    shared = creds_dir / "credentials.json"
    return str(shared) if shared.exists() else None


def get_mail_provider(purpose: str | None = None,
                      token_fallbacks: tuple[str, ...] = (),
                      **kwargs: Any) -> MailProvider:
    """Return the deployment's single MailProvider for a mail flow.

    Args:
        purpose: which flow is asking (``"ap"``, ``"om"``, ``"ar"``,
            ``"cash"``, ``"invoicing"``, ``"file-renamer"``, ...). Resolves the
            per-purpose mailbox on office365 and the per-purpose credential on
            Gmail. ``None`` resolves the default. Unknown purposes fall back to
            the default rather than erroring.
        token_fallbacks: extra purposes whose Gmail token may be borrowed when
            this purpose has none of its own (see ``mail_token_path_for``).
        **kwargs: constructor overrides (credentials_path, token_credential,
            client, scopes, service, mailbox, ...). Explicit kwargs win over
            config.

    The provider name is NEVER passed by a caller — it comes from
    ``tenant.json -> mail_provider``. ``office365`` requires a resolved
    mailbox; an app-only Graph token cannot address ``/me``.
    """
    name = mail_provider_name()

    if name == "gmail":
        from .gmail_provider import GmailProvider

        # The purpose reaches Gmail through the CREDENTIAL, not an address: the
        # token filename is what selects the delegated subject. Resolve it here
        # so no caller has to, and so a caller that forgets cannot silently land
        # on the default mailbox (or on ambient application-default creds).
        g = {**kwargs}
        if not g.get("credentials") and not g.get("service") and not g.get("credentials_path"):
            token = mail_token_path_for(purpose, token_fallbacks)
            if token:
                g["credentials_path"] = token
        # And carry the purpose itself, so delegation picks the right mailbox
        # even when no token file exists to infer it from.
        g.setdefault("purpose", purpose)
        # `mailbox` is an office365 addressing concept — on Gmail the mailbox
        # follows the credential. Dropping it here keeps GmailProvider from
        # swallowing it into **kwargs, which reads as "configured and honoured".
        g.pop("mailbox", None)
        return GmailProvider(**g)

    from .microsoft_provider import MicrosoftProvider

    # An injected client (tests) or an explicit mailbox/user_id override may
    # already pin the principal; otherwise the config-resolved mailbox is
    # mandatory for an app-only credential.
    explicit = kwargs.get("client") or kwargs.get("user_id") or kwargs.get("mailbox")
    mailbox = kwargs.get("mailbox") or mail_mailbox_for(purpose)
    if not explicit and not mailbox:
        raise ValueError(
            "tenant.json mail_provider=office365 but no mailbox resolved for "
            f"purpose {purpose!r}. Set mail_mailboxes[{purpose!r}] or "
            "mail_mailbox in config/local/tenant.json."
        )
    c = {**kwargs}
    if mailbox and "mailbox" not in kwargs:
        c["mailbox"] = mailbox
    return MicrosoftProvider(**c)


__all__ = ["get_mail_provider", "mail_provider_name", "mail_mailbox_for",
           "mail_token_path_for"]