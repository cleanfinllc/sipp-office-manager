"""Who outbound mail is from, how it is signed, and whether it is sent or drafted.

Until 2026-12-08 every vendor and offtaker email was a Gmail DRAFT for a human
to review and send ("Vendor emails are drafts, never sends"). After months of
reviewed drafts the tenant moved the O&M ticket mail and the PPA invoices to
automatic sending. That decision is CONFIG, per flow, so it can be reverted by
editing one key and is never a code change:

    company-profile.json -> outbound_email
      from_name / from_email   the From header on every draft and external send
                               (must be the mailbox itself or a verified
                               send-as alias of it; Gmail silently rewrites an
                               unverified From to the mailbox address)
      signature                appended to every vendor/offtaker body
      delivery.<flow>          "send" | "draft"   (default "draft")

Flows:

    om_vendor        dispatch, visit add-on, escalation, redispatch, close-out
    om_admin_notice  quote-approval and completion notices to the admin
    ppa_invoice      the monthly PPA invoice to each offtaker

The default is "draft" for every flow and for a missing or unknown value: an
open-source clone, or a tenant whose config predates this module, keeps the
reviewed-draft behaviour. Only an explicit "send" sends.

Even under "send", a message the platform has a reason to doubt is held as a
draft by its caller: a PPA invoice with a PDF-check flag, a 10%-uptime billing
issue or an unreadable step-2 sidecar, and an O&M visit the dispatch reviewer
FLAGGED. Holding is the caller's decision because only the caller knows the
reason; this module only answers "what does config say".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from email.utils import formataddr, parseaddr

FLOWS = ("om_vendor", "om_admin_notice", "ppa_invoice")
SEND, DRAFT = "send", "draft"
_PLACEHOLDER_MARK = "CHANGE_ME"


@dataclass(frozen=True)
class OutboundSettings:
    from_name: str = ""
    from_email: str = ""
    signature: str = ""
    delivery: dict = field(default_factory=dict)

    @property
    def from_header(self) -> str | None:
        """``"Name <addr>"`` (or bare addr), or None to use the mailbox itself."""
        if not self.from_email:
            return None
        return formataddr((self.from_name, self.from_email)) if self.from_name \
            else self.from_email

    def mode(self, flow: str) -> str:
        if flow not in FLOWS:
            raise ValueError(f"unknown outbound flow {flow!r}; expected one of {FLOWS}")
        return SEND if str(self.delivery.get(flow, DRAFT)).strip().lower() == SEND \
            else DRAFT

    def sends(self, flow: str) -> bool:
        return self.mode(flow) == SEND


def _clean(value) -> str:
    text = str(value or "").strip()
    return "" if _PLACEHOLDER_MARK in text else text


def _profile() -> dict:
    """company-profile, resolved through config_loader (config/local first).
    The one seam tests replace (tests/unit/conftest.py pins the template)."""
    try:
        from core.config_loader import get_config
        return get_config("company-profile") or {}
    except Exception:
        return {}


def outbound_settings(profile: dict | None = None) -> OutboundSettings:
    """Read ``outbound_email`` from company-profile (or the dict given).

    A placeholder (``CHANGE_ME``) value counts as unset, so the sanitized
    template neither forges a From header nor signs mail "CHANGE_ME".
    """
    if profile is None:
        profile = _profile()
    cfg = profile.get("outbound_email") or {}
    addr = _clean(cfg.get("from_email"))
    if addr and "@" not in parseaddr(addr)[1]:
        raise ValueError(f"outbound_email.from_email is not an address: {addr!r}")
    delivery = cfg.get("delivery") or {}
    return OutboundSettings(
        from_name=_clean(cfg.get("from_name")),
        from_email=parseaddr(addr)[1] if addr else "",
        signature=_clean(cfg.get("signature")),
        delivery=dict(delivery) if isinstance(delivery, dict) else {},
    )


def sign(body: str, settings: OutboundSettings | None = None) -> str:
    """Append the configured signature once. No signature configured -> unchanged."""
    s = settings or outbound_settings()
    if not s.signature:
        return body
    if s.signature in body:
        return body
    return body.rstrip() + "\n\n" + s.signature + "\n"


def contact_address(fallback: str = "", settings: OutboundSettings | None = None) -> str:
    """The address a vendor/offtaker is told to reply to: the outbound From, else ``fallback``."""
    s = settings or outbound_settings()
    return s.from_email or fallback
