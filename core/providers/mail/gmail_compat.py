"""Gmail compat helpers — the mail escape hatch is retired (backlog W9).

W3.6 introduced ``get_email_client(...)`` as a legacy-shaped adapter that
exposed ``_svc`` (the raw ``googleapiclient`` service) to consumers that had
not yet migrated onto the ``MailProvider`` protocol. Backlog W9.4 migrated every
one of those consumers; W9.5 now deletes the adapter — the ``._svc`` escape
hatch is gone. The module keeps only ``_token_scopes``, which
``GmailProvider._get_service`` uses to load stored OAuth tokens with the
scopes they were granted.
"""
from __future__ import annotations

import json
from pathlib import Path


GMAIL_SCOPE = "https://mail.google.com/"


def _token_scopes(token_path: Path) -> list[str]:
    """Scopes to load an existing token with — never narrower than the file's.

    ``from_authorized_user_file`` echoes whatever list it is given back into
    ``creds.scopes``, and a subsequent refresh writes that list to disk. Passing
    the Gmail-only SCOPES would therefore silently strip Drive from tokens that
    were granted both (token-om, token-ap), making every scope check fail even
    though the underlying Google grant still includes Drive. Never inflate a
    claim beyond Gmail either. Exact port of the deleted
    core/providers/email/gmail.py::_token_scopes.
    """
    try:
        with open(token_path, encoding="utf-8") as f:
            recorded = json.load(f).get("scopes") or []
    except Exception:
        recorded = []
    return list(recorded) if {GMAIL_SCOPE}.issubset(set(recorded)) else [GMAIL_SCOPE]


__all__ = ["_token_scopes"]