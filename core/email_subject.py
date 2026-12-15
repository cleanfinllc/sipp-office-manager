"""One subject prefix for every email the platform sends to *itself*.

Internal mail (run summaries, reminders, reports, alerts — everything addressed
to the admin/notification address) carries a configurable prefix so a single
Gmail filter can route the whole platform to one label:

    subject:"SIPP - "

**Outbound mail must not be prefixed.** In this codebase that line is already
drawn by the transport, and it is not a coincidence:

    send_message  -> internal, to the admin address  -> prefixed
    create_draft  -> vendor / offtaker draft         -> untouched
    send_external -> vendor / offtaker, sent         -> untouched (2026-12-08)

CLAUDE.md states the rule as a hard constraint ("Vendor emails are drafts,
never sends"), and `3-dispatch.py::send_email` documents itself as "used only
for internal emails to admin". So the prefix is applied in `EmailClient.send_email`
— never in `create_draft` — which makes the invariant structural rather than a
convention each new call site has to remember. A vendor draft cannot pick up the
prefix without someone first breaking the drafts-only rule.

The prefix comes from `company-profile.json` -> `internal_subject_prefix`.
Set it to "" to disable prefixing entirely.
"""

from __future__ import annotations

DEFAULT_PREFIX = "SIPP - "


def internal_subject_prefix() -> str:
    """The configured prefix, or the default if unset.

    A missing config must not silently drop the prefix — that would scatter
    mail out of the label it is meant to land in — so the default stands in
    rather than returning "". Only an explicit "" disables it.
    """
    try:
        from core.config_loader import get_config
        cfg = get_config("company-profile") or {}
    except Exception:
        return DEFAULT_PREFIX
    prefix = cfg.get("internal_subject_prefix")
    if prefix is None:
        return DEFAULT_PREFIX
    return str(prefix)


def internal_subject(subject: str) -> str:
    """Prefix an internal email subject. Idempotent.

    Idempotence is load-bearing: the prefix is applied centrally in
    `EmailClient.send_email`, and some agents build their subject through a
    helper that has already applied it. Re-prefixing would produce
    "SIPP - SIPP - ..." and break the very filter this exists to feed.
    """
    prefix = internal_subject_prefix()
    if not prefix:
        return subject
    if subject.startswith(prefix):
        return subject
    return f"{prefix}{subject}"
