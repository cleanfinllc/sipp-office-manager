"""GmailProvider — Gmail REST via google-api-python-client.

Wraps the Gmail API behind the provider-neutral ``MailProvider`` protocol.
The Google client + auth libraries are imported lazily so a machine without
them can import the package without error.

Credentials strategy (caller supplies ONE):
  - ``credentials``: a ``google.oauth2.Credentials``-like with a refresh token
  - ``credentials_path``: path to a client-secrets or stored-token JSON used by
    ``google-auth-oauthlib``
  - ``service``: an already-built ``googleapiclient.discovery.Resource``

All methods return provider-neutral types (MailMessage / MailAttachment /
MailSearchResult) so the application layer never imports googleapiclient.
"""
from __future__ import annotations

from typing import Any, Optional

from .base import (
    MailAttachment,
    MailChanges,
    MailDraft,
    SentMail,
    MailMessage,
    MailProvider,
    MailSearchResult,
    MailThreadNotFound,
    clean_cc,
)


class GmailProvider(MailProvider):
    """MailProvider over the Gmail REST API."""

    name = "gmail"

    def __init__(
        self,
        *,
        credentials: Any = None,
        credentials_path: Optional[str] = None,
        service: Any = None,
        purpose: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        self._credentials = credentials
        self._credentials_path = credentials_path
        self._service = service
        # Which flow this is ("ap", "om", ...). Under domain-wide delegation it
        # selects the impersonated mailbox. It was previously inferred ONLY from
        # the token filename, so a caller with no token file silently landed on
        # the default mailbox; an explicit purpose removes that inference step.
        self._purpose = purpose
        self._extra = kwargs

    # ── Service (lazy) ──────────────────────────────────────────────────────

    def _get_service(self):
        """Build (or reuse) the Gmail service. Imported lazily.

        Honors the same two-mode auth as the legacy provider
        (core/providers/email/gmail.py::_build_service, removed in backlog W3.6):
          - domain-wide delegation (service_account) mints its own tokens and
            touches no token file;
          - OAuth loads the stored token with the recorded scopes, refreshing or
            consenting as needed, then writes the refreshed token back.
        ``self._credentials_path`` is the per-purpose token file;
        ``self._extra`` may carry ``credentials_file`` (client secrets) and
        ``account_hint`` for the consent flow.
        """
        if self._service is not None:
            return self._service
        from core.google_delegation import (
            build_gmail_service,
            delegation_error_hint,
            is_delegation_enabled,
            purpose_from_token_name,
        )
        from pathlib import Path

        token_path = Path(self._credentials_path) if self._credentials_path else None

        if is_delegation_enabled():
            purpose = self._purpose or purpose_from_token_name(
                token_path.name if token_path else "gmail")
            try:
                return build_gmail_service(["https://mail.google.com/"], purpose)
            except Exception as exc:
                raise RuntimeError(delegation_error_hint(purpose, exc)) from exc

        from googleapiclient.discovery import build

        creds = self._credentials
        if creds is None and token_path is not None:
            # OAuth path: load with recorded scopes (never narrower), refresh
            # an expired token, and consent-mint a missing/revoked one — the
            # exact legacy state machine.
            from core.providers.mail.gmail_compat import _token_scopes
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials

            credentials_file = self._extra.get("credentials_file") or (
                token_path.parent / "credentials.json")

            if token_path.exists():
                creds = Credentials.from_authorized_user_file(
                    str(token_path), _token_scopes(token_path))

            import os
            if not creds or not creds.valid:
                if creds and creds.expired and creds.refresh_token:
                    try:
                        creds.refresh(Request())
                    except Exception as exc:
                        if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN") or os.environ.get("CLOUD_PLATFORM"):
                            raise RuntimeError(
                                f"{token_path.name} refresh rejected ({exc}). Re-mint it "
                                f"locally and upload to Secret Manager."
                            ) from exc
                        from core.google_oauth import consent_hint
                        raise RuntimeError(
                            f"{token_path.name} refresh rejected ({exc}). "
                            f"Re-mint it: {consent_hint(token_path.name)}"
                        ) from exc
                else:
                    if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN") or os.environ.get("CLOUD_PLATFORM"):
                        raise RuntimeError(
                            f"Gmail token missing/invalid in Cloud Run — "
                            f"re-run setup locally and upload {token_path.name} "
                            f"to Secret Manager."
                        )
                    from core.google_oauth import run_consent_flow
                    creds = run_consent_flow(
                        credentials_file,
                        ["https://mail.google.com/"],
                        account_hint=self._extra.get("account_hint", ""),
                        token_name=token_path.name,
                    )
                token_path.write_text(creds.to_json())

        self._service = build("gmail", "v1", credentials=creds)
        return self._service

    @staticmethod
    def _load_token(path: str, request: Any):
        """Load a stored token JSON, refreshing when expired."""
        from google.oauth2.credentials import Credentials

        import json

        with open(path) as f:
            data = json.load(f)
        creds = Credentials(
            data.get("token"),
            refresh_token=data.get("refresh_token"),
            token_uri=data.get("token_uri", "https://oauth2.googleapis.com/token"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            scopes=data.get("scopes"),
        )
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(request)
        return creds

    # ── Protocol ────────────────────────────────────────────────────────────

    @staticmethod
    def _compile_query(query: str, labels, exclude_labels) -> str:
        """Gmail dialect for a label work-queue: ``label:X -label:Y``.

        Gmail labels cannot contain spaces in a query, so they are hyphenated —
        the same normalisation `step1_fetch.py` did inline before this moved
        into the provider.
        """
        def _norm(name: str) -> str:
            return str(name).strip().replace(" ", "-")
        parts = [query.strip()] if query and query.strip() else []
        parts += [f"label:{_norm(l)}" for l in (labels or [])]
        parts += [f"-label:{_norm(l)}" for l in (exclude_labels or [])]
        return " ".join(parts)

    def fetch_messages(
        self,
        query: str = "",
        max_results: int = 50,
        page_token: Optional[str] = None,
        labels: Optional[list[str]] = None,
        exclude_labels: Optional[list[str]] = None,
        hydrate: bool = True,
        newer_than_days: Optional[int] = None,
        has_attachments: Optional[bool] = None,
        exclude_from: Optional[list[str]] = None,
        folder_scope: str = "default",
        after: Optional[str] = None,
        before: Optional[str] = None,
    ) -> MailSearchResult:
        svc = self._get_service()
        # W11.4: structured concepts compile natively into Gmail's dialect —
        # the portable way to express the O&M queries that used Gmail-only
        # operators (newer_than, has:attachment, -from:, in:sent/anywhere,
        # after/before).
        terms = [self._compile_query(query, labels, exclude_labels)]
        if newer_than_days:
            terms.append(f"newer_than:{int(newer_than_days)}d")
        if has_attachments is not None:
            terms.append("has:attachment" if has_attachments else "-has:attachment")
        terms += [f"-from:{dom}" for dom in (exclude_from or []) if dom]
        if after:
            terms.append(f"after:{after}")
        if before:
            terms.append(f"before:{before}")
        terms.append(_gmail_scope_term(folder_scope))
        q = " ".join(t for t in terms if t)
        resp = (
            svc.users()
            .messages()
            .list(userId="me", q=q or None, maxResults=max_results,
                  pageToken=page_token or None)
            .execute()
        )
        items = resp.get("messages", [])
        if hydrate:
            msgs = [self._to_message(svc, m["id"]) for m in items]
        else:
            # Gmail's list returns {id, threadId} and nothing else, so
            # hydrating costs one extra round trip per message. Callers that
            # only need identity (thread dedup, "then fetch the full message")
            # skip it — see the protocol docstring.
            msgs = [
                MailMessage(message_id=m["id"],
                            thread_id=m.get("threadId", "") or "",
                            raw=dict(m))
                for m in items
            ]
        return MailSearchResult(
            messages=msgs,
            next_page_token=resp.get("nextPageToken"),
        )

    def _to_message(self, svc, message_id: str, include_body: bool = False) -> MailMessage:
        try:
            if include_body:
                meta = (
                    svc.users()
                    .messages()
                    .get(userId="me", id=message_id, format="full")
                    .execute()
                )
            else:
                meta = (
                    svc.users()
                    .messages()
                    .get(userId="me", id=message_id,
                         format="metadata",
                         metadataHeaders=["From", "To", "Subject", "Date"])
                    .execute()
                )
        except Exception:
            return MailMessage(message_id=message_id, raw={})
        headers = _headers(meta)
        has_att = any(
            part.get("filename")
            for part in meta.get("payload", {}).get("parts", [])
            if part.get("filename")
        )
        return MailMessage(
            message_id=message_id,
            subject=headers.get("subject", ""),
            from_=headers.get("from", ""),
            to=_split_addresses(headers.get("to", "")),
            date=headers.get("date"),
            body=_gmail_body_text(meta.get("payload", {})) if include_body else "",
            html_body=_gmail_html_body(meta.get("payload", {})) if include_body else "",
            thread_id=meta.get("threadId", "") or "",
            has_attachments=bool(has_att),
            raw=meta,
        )

    def fetch_attachments(self, message_id: str) -> list[MailAttachment]:
        svc = self._get_service()
        msg = svc.users().messages().get(userId="me", id=message_id).execute()
        out: list[MailAttachment] = []
        for part in _walk_parts(msg.get("payload", {})):
            if part.get("filename") and part.get("body", {}).get("attachmentId"):
                att = (
                    svc.users()
                    .messages()
                    .attachments()
                    .get(userId="me", messageId=message_id,
                         id=part["body"]["attachmentId"])
                    .execute()
                )
                out.append(MailAttachment(
                    filename=part["filename"],
                    content=_b64url_decode(att.get("data", "")),
                    content_type=part.get("mimeType", "application/octet-stream"),
                ))
        return out

    @staticmethod
    def _build_raw(to, subject, body, html_body=None, attachments=None,
                   from_addr=None, cc=None) -> str:
        """One MIME builder for send_message and create_draft.

        The two were byte-identical apart from a comment, so an HTML or
        attachment fix applied to one could silently miss the other — which is
        the failure mode this whole area keeps producing. Note what is NOT here:
        internal_subject(). The prefix belongs to send_message alone, and
        keeping it out of the shared builder is what makes "drafts are never
        prefixed" structural rather than remembered.
        """
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.mime.base import MIMEBase
        from email import encoders
        import base64

        rcpt = to if isinstance(to, list) else [to]
        mime = MIMEMultipart()
        # Canonical RFC 5322 casing. These were lowercase, and Gmail stores
        # header names verbatim — so our own sent mail came back with a `subject`
        # key while `Date`/`From` (which Gmail adds itself) came back
        # capitalized. See _headers() for the half of this that actually bit.
        mime["To"] = ", ".join(rcpt)
        cc_list = clean_cc(cc, rcpt)
        if cc_list:
            mime["Cc"] = ", ".join(cc_list)
        mime["Subject"] = subject
        if from_addr:
            mime["From"] = from_addr
            # Reply-To names the From explicitly. Without it, a reply from a
            # mailbox that OWNS the From alias (operations@ is a send-as alias
            # of the delegated mailbox) is treated by Gmail as a reply to its
            # own sent mail and goes to the original recipients — the operator
            # replied to an operations@ message and it was addressed to their
            # personal address (2026-12-08). For everyone else it changes
            # nothing: replies already went to From.
            mime["Reply-To"] = from_addr
        # HTML (backlog W9.3): plain+html nest in a multipart/alternative so
        # clients choose; attachments stay at the outer mixed level.
        if html_body:
            alt = MIMEMultipart("alternative")
            alt.attach(MIMEText(body, "plain"))
            alt.attach(MIMEText(html_body, "html"))
            mime.attach(alt)
        else:
            mime.attach(MIMEText(body, "plain"))
        for att in attachments or []:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(att.content)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment",
                            filename=att.filename)
            mime.attach(part)
        return base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")

    def send_message(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: Optional[str] = None,
        attachments: Optional[list[MailAttachment]] = None,
        from_addr: Optional[str] = None,
    ) -> str:
        # Hard rule (core/email_subject.py, CLAUDE.md): send == internal, to the
        # admin address, so it carries the internal subject prefix. Vendor mail
        # must go through create_draft, which never prefixes.
        from core.email_subject import internal_subject
        # S4: send is internal-only — the recipient must be a configured
        # admin/notification address or this raises.
        from core.mail_recipients import assert_recipient_allowed
        assert_recipient_allowed(to)
        subject = internal_subject(subject)
        raw = self._build_raw(to, subject, body, html_body, attachments, from_addr)
        svc = self._get_service()
        sent = (
            svc.users()
            .messages()
            .send(userId="me", body={"raw": raw})
            .execute()
        )
        return sent.get("id", "")

    # ── EmailClient parity methods (backlog W3.2) ───────────────────────────

    def get_full_message(self, message_id: str) -> dict:
        """Return the FULL Gmail message payload dict (parts, attachmentIds, body).

        Backlog W3.6: consumers that parse body parts / attachment metadata
        (previously the raw googleapiclient surface) get the full payload here
        without importing a transport.
        """
        svc = self._get_service()
        return svc.users().messages().get(
            userId="me", id=message_id, format="full"
        ).execute()

    def get_message(self, message_id: str, include_body: bool = False) -> MailMessage:
        """Provider-neutral message metadata (+ body text when asked).

        ``include_body=True`` fetches the full message and populates
        ``MailMessage.body`` with the decoded plain-text body — newlines and
        tabs INTACT, because the O&M parsers are line- and column-based — and
        ``MailMessage.html_body`` with the raw HTML part when there is one, so
        a caller gets both halves the Gmail ``payload.parts`` walk used to give
        it.
        """
        return self._to_message(self._get_service(), message_id, include_body=include_body)

    def download_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> bytes:
        svc = self._get_service()
        att = (
            svc.users()
            .messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
            .execute()
        )
        return _b64url_decode(att.get("data", ""))

    def create_draft(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: Optional[str] = None,
        attachments: Optional[list[MailAttachment]] = None,
        from_addr: Optional[str] = None,
        cc: str | list[str] | None = None,
    ) -> MailDraft:
        # Deliberately NO internal_subject() here — vendor drafts are never
        # prefixed (structural rule). See core/email_subject.py.
        raw = self._build_raw(to, subject, body, html_body, attachments, from_addr, cc)
        svc = self._get_service()
        resp = (
            svc.users()
            .drafts()
            .create(userId="me", body={"message": {"raw": raw}})
            .execute()
        )
        msg_id = resp.get("message", {}).get("id", "")
        return MailDraft(draft_id=resp.get("id", ""), message_id=msg_id, subject=subject)

    def send_external(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: Optional[str] = None,
        attachments: Optional[list[MailAttachment]] = None,
        from_addr: Optional[str] = None,
        cc: str | list[str] | None = None,
    ) -> SentMail:
        # External: NO internal_subject(), NO admin allowlist (see base.py).
        raw = self._build_raw(to, subject, body, html_body, attachments, from_addr, cc)
        sent = (
            self._get_service()
            .users()
            .messages()
            .send(userId="me", body={"raw": raw})
            .execute()
        )
        return SentMail(message_id=sent.get("id", ""),
                        thread_id=sent.get("threadId", ""), subject=subject)

    def list_drafts(self, query: str = "", max_results: int = 50) -> list[MailDraft]:
        svc = self._get_service()
        resp = (
            svc.users()
            .drafts()
            .list(userId="me", q=query or None, maxResults=max_results)
            .execute()
        )
        out: list[MailDraft] = []
        for d in resp.get("drafts", []):
            did = d.get("id", "")
            mid = d.get("message", {}).get("id", "")
            # Cheap stub: fetch the draft's message subject via metadata.
            subject = ""
            try:
                meta = (
                    svc.users()
                    .messages()
                    .get(userId="me", id=mid, format="metadata",
                         metadataHeaders=["Subject"])
                    .execute()
                )
                subject = next(
                    (h["value"] for h in meta.get("payload", {}).get("headers", [])
                     if h.get("name") == "Subject"),
                    "",
                )
            except Exception:
                pass
            out.append(MailDraft(draft_id=did, message_id=mid, subject=subject))
        return out

    def delete_draft(self, draft_id: str) -> None:
        self._get_service().users().drafts().delete(
            userId="me", id=draft_id
        ).execute()

    def list_labels(self) -> list[dict]:
        resp = (
            self._get_service()
            .users()
            .labels()
            .list(userId="me")
            .execute()
        )
        return [{"id": l.get("id", ""), "name": l.get("name", "")}
                for l in resp.get("labels", [])]

    def create_label(self, name: str) -> dict:
        with_ = {
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
            "name": name,
        }
        resp = (
            self._get_service()
            .users()
            .labels()
            .create(userId="me", body=with_)
            .execute()
        )
        return {"id": resp.get("id", ""), "name": resp.get("name", "")}

    def modify_message_labels(
        self,
        message_id: str,
        add_label_ids: list[str] | None = None,
        remove_label_ids: list[str] | None = None,
    ) -> None:
        body: dict[str, Any] = {}
        if add_label_ids:
            body["addLabelIds"] = list(add_label_ids)
        if remove_label_ids:
            body["removeLabelIds"] = list(remove_label_ids)
        if body:
            (
                self._get_service()
                .users()
                .messages()
                .modify(userId="me", id=message_id, body=body)
                .execute()
            )

    # ── Incremental sync ────────────────────────────────────────────────────

    def changes_since(self, cursor: str | None) -> MailChanges:
        """Gmail ``users.history.list`` since ``cursor`` (a historyId string).

        Paged to exhaustion: an unpaged read starves (CLAUDE.md). ``SENT``
        messages appear in history as ``messagesAdded`` too, so an operator
        reply on a thread is picked up — it is a case event.

        An expired ``startHistoryId`` (Gmail answers 404) returns
        ``reset=True`` with the CURRENT historyId from ``users.getProfile``:
        that is "re-baseline and rescan", never "nothing new".
        """
        svc = self._get_service()
        try:
            profile = svc.users().getProfile(userId="me").execute()
            current = str((profile or {}).get("historyId") or "")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"gmail getProfile failed: {exc}") from exc

        if not cursor:
            return MailChanges([], current, reset=False)

        ids: list[str] = []
        page_token = None
        next_cursor = current
        try:
            while True:
                kwargs: dict[str, Any] = {
                    "userId": "me",
                    "startHistoryId": str(cursor),
                    "historyTypes": ["messageAdded"],
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                resp = svc.users().history().list(**kwargs).execute()
                for record in (resp or {}).get("history") or []:
                    for added in record.get("messagesAdded") or []:
                        mid = (added.get("message") or {}).get("id")
                        if mid and mid not in ids:
                            ids.append(mid)
                next_cursor = str((resp or {}).get("historyId") or next_cursor)
                page_token = (resp or {}).get("nextPageToken")
                if not page_token:
                    break
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "resp", None), "status", None)
            # The status code, or googleapiclient's own rendering of it
            # ("<HttpError 404 ..."). A bare "404" substring matched digits
            # inside a history id and turned an unrelated failure into a reset.
            if status == 404 or (status is None and "HttpError 404" in str(exc)):
                return MailChanges([], current, reset=True)
            raise
        return MailChanges(ids, next_cursor, reset=False)

    def get_thread(self, thread_id: str) -> dict:
        """The full thread. A stale id raises ``MailThreadNotFound``.
        Gmail 404s a missing thread on its own, which is why the O&M recovery
        paths could pattern-match ``"404" in str(e)`` and work. Normalising it
        to the same exception the Microsoft provider raises makes the two
        backends behave identically at the type level, so a caller can key on
        the TYPE and stop parsing error strings — the string match stays only
        as a belt-and-braces for anything that still does.

        A 400 is deliberately NOT translated: Gmail answers a malformed id
        (``"nonexistent-thread-id-0000"`` — its ids are hex) with
        ``400 invalid id value``, and that is a programming error, not a stale
        id. Conflating the two would let a bad id look like a recoverable
        thread and send recovery hunting for a subject that was never sent.
        """
        try:
            thread = (
                self._get_service()
                .users()
                .threads()
                .get(userId="me", id=thread_id, format="full")
                .execute()
            )
        except Exception as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status == 404 or "404" in str(exc) or "notFound" in str(exc):
                raise MailThreadNotFound(thread_id, provider=self.name) from exc
            raise
        if not (thread or {}).get("messages"):
            # Symmetry with the Microsoft provider: a thread with no messages
            # is indistinguishable from "the vendor has not replied", which is
            # the reading that stopped recovery from ever firing.
            raise MailThreadNotFound(thread_id, provider=self.name)
        return thread

    def close(self) -> None:
        try:
            if self._service is not None:
                self._service.close()
        except Exception:
            pass


# ── Helpers ─────────────────────────────────────────────────────────────────

#: ``folder_scope`` -> the Gmail operator that expresses it. ``"default"`` maps
#: to no operator at all (Gmail's own default: everything but spam and trash).
#: An unknown scope is an ERROR, not a silent fall-through to the default —
#: a typo that quietly searches the whole mailbox is the failure mode this
#: whole parameter exists to remove.
_GMAIL_SCOPES = {
    "default": "",
    "inbox": "in:inbox",
    "sent": "in:sent",
    "anywhere": "in:anywhere",
}


def _gmail_scope_term(folder_scope: str) -> str:
    try:
        return _GMAIL_SCOPES[folder_scope or "default"]
    except KeyError:
        raise ValueError(
            f"unknown folder_scope {folder_scope!r} — expected one of "
            f"{sorted(_GMAIL_SCOPES)}"
        ) from None


def _gmail_body_text(payload: dict) -> str:
    """Extract plain text from a Gmail payload, recursively, LINE STRUCTURE INTACT.

    Prefers text/plain parts; falls back to stripped text/html only when the
    message carries no plain part at all. This promotes the decoders the O&M
    scripts hand-rolled (1-parse-alsoEnergy.py decode_body, 6-vendor-reports.py
    _body_text) into the provider so reading a message through the protocol
    yields the same text — and callers can stop walking ``payload.parts``.

    **Never collapse whitespace here.** The first version of this helper ended
    every branch with ``re.sub(r"\\s+", " ", ...)``, which returned each message
    as a single line and silently disabled two line-based parsers that had been
    correct for months:

      - ``6-vendor-reports.py::_strip_quoted`` walks ``splitlines()`` to cut the
        quoted history off a reply. With one line, none of its ``>`` / ``From:``
        / ``On … wrote:`` sentinels can match, so the ENTIRE quoted thread
        reached the classifier and old problem descriptions re-ticketed
        themselves as fresh vendor reports — the exact failure that function's
        docstring exists to prevent.
      - ``1-parse-alsoEnergy.py::_parse_brief_rows`` splits rows on ``\\n`` and
        columns on ``\\t``/two-or-more spaces. Collapsing removes both, so the
        daily brief parsed zero rows and logged "skipped".

    Only the HTML fallback normalises whitespace, because stripping tags leaves
    the layout newlines meaningless anyway.
    """
    import re

    parts = payload.get("parts") or []
    if not parts:
        mime = payload.get("mimeType", "")
        data = payload.get("body", {}).get("data", "")
        if not data:
            return ""
        try:
            text = _b64url_decode(data).decode("utf-8", errors="replace")
        except Exception:
            return ""
        if "html" in mime:
            text = re.sub(r"<[^>]+>", " ", text)
            return re.sub(r"\s+", " ", text).strip()
        return text

    plain = ""
    for p in parts:
        if p.get("mimeType") == "text/plain":
            plain += _gmail_body_text(p)
        elif p.get("mimeType", "").startswith("multipart"):
            plain += _gmail_body_text(p)
    if plain.strip():
        return plain

    html = ""
    for p in parts:
        if p.get("mimeType") == "text/html":
            html += _gmail_body_text(p)
    return html


def _gmail_html_body(payload: dict) -> str:
    """The RAW html source of a Gmail payload's text/html parts, recursively.

    Separate from ``_gmail_body_text`` because the O&M parsers want the real
    markup, not a tag-stripped approximation: both ``_parse_brief_rows`` and
    ``_parse_format_b_html`` run an HTML *table* parser over it and treat the
    text fallback as the weaker path. A provider that always returned "" here
    did not fail — it quietly took the weaker path on every run.
    """
    parts = payload.get("parts") or []
    if not parts:
        if "html" not in payload.get("mimeType", ""):
            return ""
        data = payload.get("body", {}).get("data", "")
        if not data:
            return ""
        try:
            return _b64url_decode(data).decode("utf-8", errors="replace")
        except Exception:
            return ""

    html = ""
    for p in parts:
        mt = p.get("mimeType", "")
        if mt == "text/html" or mt.startswith("multipart"):
            html += _gmail_html_body(p)
    return html


def _headers(payload: dict) -> dict[str, str]:
    """Gmail message headers, keyed LOWERCASE.

    RFC 5322 header names are case-insensitive and Gmail returns each one
    exactly as the sender wrote it — so a case-sensitive `headers["Subject"]`
    reads inbound mail fine (senders use canonical casing) and silently misses
    our own.

    That is not hypothetical. This provider wrote `mime["to"]` / `mime["subject"]`
    lowercase, so every message the platform sent came back from
    `fetch_messages()` / `get_message()` with `subject=""` and `to=[]`, while
    `Date` and `From` — the two headers Gmail adds itself, capitalized — came
    back fine. Found 2026-08-11 by a live test polling for a message it had just
    sent and never finding it; no mocked test could catch it, because the fake
    returns whatever casing the test author typed.

    The senders now write canonical casing too, but this is the fix that holds:
    a correspondent may use any casing at all.
    """
    return {
        str(h.get("name", "")).lower(): h.get("value", "")
        for h in payload.get("payload", {}).get("headers", [])
    }


def _split_addresses(raw: str) -> list[str]:
    """Split an RFC-ish recipient header into a list of bare addresses."""
    if not raw:
        return []
    import re
    return [a.strip() for a in re.split(r"[;,]", raw) if a.strip()]


def _walk_parts(payload: dict):
    """Yield all payload parts (recursively) that may carry content."""
    if payload.get("parts"):
        for p in payload["parts"]:
            yield from _walk_parts(p)
    else:
        yield payload


def _b64url_decode(data: str) -> bytes:
    import base64
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


__all__ = ["GmailProvider"]