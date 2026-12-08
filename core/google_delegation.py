"""Service-account Gmail auth via Google Workspace domain-wide delegation.

OAuth user tokens are the historical auth path for every Gmail-touching agent,
and they carry an operational cost: a consent screen in Testing status revokes
refresh tokens after 7 days, and even a published app revokes them when the
account's password changes. Both mean unattended agents stop working with an
opaque ``invalid_grant``.

With domain-wide delegation the service account signs its own JWT and exchanges
it for an access token on every run, impersonating a mailbox in the Workspace
domain. There is no refresh token, so there is nothing to expire or revoke.

**Opt-in.** ``gmail_auth`` in ``config/tenant.json`` selects the mode and
defaults to ``"oauth"``, so absent configuration behaves exactly as before:

    {
      "gmail_auth": "service_account",
      "gmail_delegated_user": "ops@example.com",
      "gmail_delegated_users": {"ar": "billing@example.com"}
    }

``gmail_delegated_users`` overrides the default subject per purpose (``om``,
``ap``, ``ar``, ``cash``, ``invoicing``) for deployments that read separate
mailboxes. Falls back to ``gmail_delegated_user``, then to the
company-profile sender address.

Requires a Workspace super-admin to authorize the service account's numeric
client ID for the requested scopes — see docs/gmail-service-account.md.
"""
from __future__ import annotations

import os
import pathlib

MODE_OAUTH = "oauth"
MODE_SERVICE_ACCOUNT = "service_account"

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_SA_KEY = REPO_ROOT / "credentials" / "sipp-runner-key.json"


def _tenant() -> dict:
    from core.config_loader import get_config
    return get_config("tenant") or {}


def gmail_auth_mode() -> str:
    """``"service_account"`` or ``"oauth"`` (the default).

    ``GMAIL_AUTH`` overrides config, so a single agent or a cloud job can be
    flipped without editing tenant config.
    """
    mode = (os.environ.get("GMAIL_AUTH") or _tenant().get("gmail_auth") or MODE_OAUTH)
    mode = str(mode).strip().lower()
    return MODE_SERVICE_ACCOUNT if mode in ("service_account", "sa", "delegated") else MODE_OAUTH


def is_delegation_enabled() -> bool:
    return gmail_auth_mode() == MODE_SERVICE_ACCOUNT


def drive_auth_mode() -> str:
    """Drive's auth mode, defaulting to whatever Gmail uses.

    The Admin console authorizes Gmail and Drive scopes together on one client
    ID, so a deployment that delegates Gmail can delegate Drive too. ``DRIVE_AUTH``
    or tenant ``drive_auth`` can pin Drive independently.
    """
    explicit = os.environ.get("DRIVE_AUTH") or _tenant().get("drive_auth")
    if explicit:
        mode = str(explicit).strip().lower()
        return MODE_SERVICE_ACCOUNT if mode in ("service_account", "sa", "delegated") else MODE_OAUTH
    return gmail_auth_mode()


def is_drive_delegation_enabled() -> bool:
    return drive_auth_mode() == MODE_SERVICE_ACCOUNT


def purpose_from_token_name(token_name: str) -> str:
    """``"token-ar.json"`` -> ``"ar"``. Tolerates a bare purpose."""
    return token_name.removeprefix("token-").removesuffix(".json")


def sa_key_path() -> pathlib.Path | None:
    """Locate the service-account key, mirroring the Drive provider's order.

    A key file is required: only ``service_account.Credentials`` supports
    ``with_subject``, so an attached Cloud Run identity cannot impersonate a
    user without going through the IAM Credentials API. In cloud deployments the
    key is materialized from Secret Manager and pointed at by
    ``GOOGLE_APPLICATION_CREDENTIALS``.
    """
    env = os.environ.get("GMAIL_SA_KEY_FILE") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if env and pathlib.Path(env).exists():
        return pathlib.Path(env)
    if DEFAULT_SA_KEY.exists():
        return DEFAULT_SA_KEY
    return None


def mailbox_for_purpose(purpose: str | None) -> str:
    """Which mailbox a flow reads and writes — the ONE resolver, both backends.

    Order:
      1. ``mail_mailboxes``[purpose]      (W9, backend-neutral, per-purpose)
      2. ``gmail_delegated_users``[purpose] (pre-W9 Gmail-specific, per-purpose)
      3. ``$GMAIL_DELEGATED_USER``
      4. ``mail_mailbox``                 (W9, backend-neutral default)
      5. ``gmail_delegated_user``         (pre-W9 default)
      6. company-profile sender (``gmail.from_email`` -> ``admin_email``)

    Two config trees exist because ``gmail_delegated_users`` predates W9's
    ``mail_mailboxes``. They MUST resolve through one function: while
    ``core.providers.mail.factory`` read only the ``mail_*`` keys and this
    module read only the ``gmail_*`` keys, setting ``mail_mailboxes`` on a
    Gmail tenant did nothing at all — the documented switch was a no-op on the
    backend that ships by default. The W9 keys win where both are set, and the
    older keys keep working untouched.
    """
    tenant = _tenant()

    per_purpose_new = tenant.get("mail_mailboxes") or {}
    if isinstance(per_purpose_new, dict) and purpose and per_purpose_new.get(purpose):
        return str(per_purpose_new[purpose]).strip()

    per_purpose = tenant.get("gmail_delegated_users") or {}
    if isinstance(per_purpose, dict) and purpose and per_purpose.get(purpose):
        return str(per_purpose[purpose]).strip()

    env = os.environ.get("GMAIL_DELEGATED_USER")
    if env:
        return env.strip()

    if tenant.get("mail_mailbox"):
        return str(tenant["mail_mailbox"]).strip()

    if tenant.get("gmail_delegated_user"):
        return str(tenant["gmail_delegated_user"]).strip()

    from core.config_loader import get_config
    company = get_config("company-profile") or {}
    return str(
        company.get("gmail", {}).get("from_email")
        or company.get("admin_email")
        or tenant.get("admin_email")
        or ""
    ).strip()


def delegated_subject(purpose: str) -> str:
    """Which mailbox to impersonate for `purpose` (see `mailbox_for_purpose`)."""
    return mailbox_for_purpose(purpose)


def delegated_credentials(scopes, purpose: str):
    """Build impersonating credentials for `purpose`.

    Raises:
        RuntimeError: If the key file or the subject mailbox is unresolvable.
    """
    from google.oauth2 import service_account

    key = sa_key_path()
    if key is None:
        raise RuntimeError(
            "gmail_auth=service_account but no service-account key found. "
            f"Set GMAIL_SA_KEY_FILE or GOOGLE_APPLICATION_CREDENTIALS, or place "
            f"the key at {DEFAULT_SA_KEY}."
        )

    subject = delegated_subject(purpose)
    if not subject:
        raise RuntimeError(
            f"gmail_auth=service_account but no mailbox to impersonate for "
            f"'{purpose}'. Set gmail_delegated_user in config/local/tenant.json "
            f"(or gmail_delegated_users['{purpose}'])."
        )

    creds = service_account.Credentials.from_service_account_file(
        str(key), scopes=list(scopes)
    )
    return creds.with_subject(subject)


def build_gmail_service(scopes, purpose: str):
    """A Gmail API client authenticated by domain-wide delegation."""
    from googleapiclient.discovery import build

    creds = delegated_credentials(scopes, purpose)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def delegation_error_hint(purpose: str, exc: Exception) -> str:
    """Turn an authorization failure into the admin action that fixes it."""
    text = str(exc)
    key = sa_key_path()
    client_id = ""
    if key is not None:
        try:
            import json
            client_id = json.loads(key.read_text()).get("client_id", "")
        except Exception:
            pass

    if "unauthorized_client" in text or "not authorized" in text.lower():
        return (
            f"Domain-wide delegation is not authorized for this service account. "
            f"A Workspace super-admin must add client ID {client_id or '<see key file>'} "
            f"with the Gmail scope under Admin console -> Security -> Access and data "
            f"control -> API controls -> Domain-wide delegation. "
            f"Verify with: python3 setup/check-gmail-delegation.py"
        )
    if "invalid_grant" in text:
        return (
            f"Impersonation of '{delegated_subject(purpose)}' was refused. Confirm the "
            f"mailbox exists in the Workspace domain and that the scope list matches "
            f"exactly what the admin authorized. "
            f"Verify with: python3 setup/check-gmail-delegation.py"
        )
    return f"Delegated Gmail auth failed for '{purpose}': {text}"
