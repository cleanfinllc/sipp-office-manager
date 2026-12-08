"""Mail provider abstraction — Gmail + Microsoft 365 (Outlook).

Exposes a common ``MailProvider`` protocol so agents/dashboard code never
imports provider SDKs directly. Providers:
  - GmailProvider      → google-api-python-client (Gmail API, user-managed OAuth)
  - MicrosoftProvider  → msgraph-sdk-python + azure-identity (Graph)

The application is provider-agnostic: it asks
``get_mail_provider(purpose=...)`` for an instance and calls only the methods on
``MailProvider``. It never names a provider — the backend is one key,
``config/tenant.json -> mail_provider``, for the whole deployment (backlog W9).
``purpose`` names the FLOW ("ap", "om", ...), which resolves that flow's mailbox
on office365 and that flow's credential on Gmail.
"""
from __future__ import annotations

from .base import MailAttachment, MailMessage, MailProvider
from .factory import get_mail_provider

__all__ = ["MailProvider", "MailMessage", "MailAttachment", "get_mail_provider"]