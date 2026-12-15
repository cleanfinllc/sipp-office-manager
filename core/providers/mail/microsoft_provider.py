"""MicrosoftProvider — Microsoft 365 (Outlook) mail via Microsoft Graph.

Uses the canonical ``msgraph-sdk-python`` + ``azure-identity`` stack. The SDKs
are imported lazily so a machine without them can import the package cleanly.

Credentials: pass an ``azure-identity`` ``TokenCredential`` (e.g.
``DefaultAzureCredential``, ``ClientSecretCredential``, ``DeviceCodeCredential``)
or a pre-built ``GraphServiceClient``. If ``token_credential`` is given, the
client is built here with permission scope ``Mail.ReadWrite`` + ``Mail.Send``
(via ``api.APIClientConfiguration`` — a plain default works for most flows).

The msgraph SDK is fully async — every call returns a coroutine and query
parameters are passed via ``RequestConfiguration``, never as invented kwargs.
The MailProvider protocol is synchronous, so the async calls are bridged via
``_run`` (see ``core/providers/storage/_graph_base``).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..storage._graph_base import _run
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

_GRAPH_ROOT = "https://graph.microsoft.com/v1.0"

# The FIRST delta walk enumerates the whole folder just to obtain a delta link.
# At Graph's default page size a large inbox ran into the old 200-page cap, so
# the cursor was never established and every poll failed the same way.
_DELTA_PAGE_SIZE = 100
_DELTA_MAX_PAGES = 2000


def _odata_str(value: str) -> str:
    """A string literal for an OData filter — single quotes are doubled."""
    return "'" + str(value).replace("'", "''") + "'"


def _category_filter(labels, exclude_labels) -> str | None:
    """Graph dialect for a label work-queue.

    Gmail says ``label:X -label:X/Completed``. KQL has neither ``label:`` nor
    leading-minus negation, so the equivalent is an OData ``$filter`` over the
    message's categories — the recorded Gmail-label <-> Graph-category mapping:

        categories/any(c:c eq 'X') and not(categories/any(c:c eq 'X/Completed'))

    ``$filter`` rather than ``$search`` on purpose: this is an exact, machine
    driven predicate, and ``$search`` is relevance-oriented full text. A work
    queue that silently drops a message because it ranked poorly would starve
    exactly the way AP intake already starved once on unpaginated Gmail reads.
    """
    clauses = [f"categories/any(c:c eq {_odata_str(l)})" for l in (labels or [])]
    clauses += [f"not(categories/any(c:c eq {_odata_str(l)}))"
                for l in (exclude_labels or [])]
    return " and ".join(clauses) if clauses else None


def _odata_datetime(value) -> str | None:
    """Normalize an ISO date/datetime to the bare OData DateTimeOffset literal.

    Accepts ``YYYY-MM-DD``, ``YYYY/MM/DD`` (Gmail's date-clause dialect, used
    by the PPA scripts' after:/before:), or a full ISO timestamp, and emits the
    UNQUOTED UTC ISO form Graph accepts for ``receivedDateTime`` filters.

    Verified live against the Contoso tenant 2026-08-11: quoting it as a
    string (``'...'``) fails with "incompatible types Edm.DateTimeOffset and
    Edm.String", and the OData ``datetime'...'`` literal is rejected as an
    "Unrecognized 'Edm.String' literal". The documented Graph form is the
    bare literal, e.g. ``receivedDateTime ge 2022-01-01T00:00:00Z``.

    An offset is CONVERTED to UTC, not truncated. The first version matched
    the offset with a regex and replaced it with ``Z``, so
    ``2026-08-11T00:00:00-07:00`` became ``2026-08-11T00:00:00Z`` and every
    date window shifted by seven hours while the docstring claimed it had been
    normalised.
    """
    s = str(value).strip()
    if not s:
        return None
    # Gmail after:/before: use YYYY/MM/DD; Graph needs ISO.
    s = s.replace("/", "-")
    if "T" not in s:
        s = s + "T00:00:00"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"cannot parse {value!r} as a date/datetime for a Graph "
            "receivedDateTime filter — expected YYYY-MM-DD, YYYY/MM/DD or ISO 8601"
        ) from None
    if dt.tzinfo is None:
        # A bare wall-clock timestamp is read as UTC: that is what the callers
        # mean (Gmail's after:/before: are date-only) and guessing a local zone
        # would make the same query return different rows on different hosts.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _graph_mail_filter(
    labels=None,
    exclude_labels=None,
    newer_than_days=None,
    has_attachments=None,
    exclude_from=None,
    after=None,
    before=None,
) -> str | None:
    """Compile the structured fetch concepts into a Graph ``$filter``.

    W11.4: the Gmail-only operators the O&M/PPA scripts used map to OData
    predicates, verified live against the tenant on 2026-08-11:

        newer_than:Nd   -> receivedDateTime ge <now - Nd>
        has:attachment  -> hasAttachments eq true
        -from:domain    -> not(contains(from/emailAddress/address,'domain'))
        after:/before:  -> receivedDateTime ge/le <ISO>  (iso8601)

    Returns None when nothing is present, so the caller can fall back to
    ``$search`` for a free-text ``query`` ($filter and $search cannot be
    combined on this collection — the structured predicate wins).
    """
    clauses: list[str] = []
    clauses += [f"categories/any(c:c eq {_odata_str(l)})" for l in (labels or [])]
    clauses += [f"not(categories/any(c:c eq {_odata_str(l)}))"
                for l in (exclude_labels or [])]
    if newer_than_days:
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(newer_than_days))
        clauses.append(f"receivedDateTime ge {_odata_datetime(cutoff.isoformat())}")
    if has_attachments is not None:
        clauses.append(f"hasAttachments eq {'true' if has_attachments else 'false'}")
    for dom in (exclude_from or []):
        if dom:
            clauses.append(
                f"not(contains(from/emailAddress/address,{_odata_str(dom)}))")
    if after:
        clauses.append(f"receivedDateTime ge {_odata_datetime(after)}")
    if before:
        clauses.append(f"receivedDateTime le {_odata_datetime(before)}")
    return " and ".join(clauses) if clauses else None


#: One ``subject:``/``from:`` operator term anywhere in a query string. The
#: value is either double-quoted (``subject:"Site Uptime Report"``) or a bare
#: run of non-space, non-quote, non-paren characters (``from:ops@x.com``).
_QUERY_OPERATOR_RE = re.compile(
    r'(?P<op>subject|from):\s*(?:"(?P<quoted>[^"]*)"|(?P<bare>[^\s"\'()]+))',
    re.IGNORECASE,
)

#: What is left over once the operator terms are removed and is still
#: STRUCTURAL rather than content: grouping parens and the OR/AND keywords.
_QUERY_NOISE_RE = re.compile(r'[()\s]+|\bOR\b|\bAND\b')


def _graph_query_filter(query: str) -> list[str]:
    """Portable subject:/from: clauses of a `query`, compiled into $filter terms.

    Graph forbids combining ``$filter`` and ``$search`` on the message
    collection, so when the structured params (dates / attachments / excludes /
    labels) produce a ``$filter`` the free-text ``query`` cannot also go into
    ``$search``. The documented portable operators (``subject:"X"``, ``from:``)
    are instead compiled into additional ``$filter`` clauses so a subject +
    date + attachment search survives as one predicate.

    Compilation rules, and why each one is what it is:

    - **Operators are found anywhere in the string, not just at its start.**
      The first version split on ``\\s+OR\\s+`` and ran an ANCHORED ``re.match``
      per token, so it saw only whichever operator happened to lead a token.
      ``subject:"Mar 2026 PPA Invoice" from:"billing@vendor.com"`` compiled to
      the subject alone: the per-LLC sender constraint — the only thing keeping
      one LLC's invoice from matching another's subject prefix — vanished, and
      ``messages[0]`` could be a different entity's invoice. A token that began
      with a grouping ``(`` matched nothing at all, so
      ``(subject:"A" OR subject:"B")`` silently dropped ``A``.
    - **Same-operator terms are OR'd; different operators are AND'd.** That is
      Gmail's own semantics and what every caller in the repo writes:
      ``(subject:A OR subject:B) (from:x OR from:y)`` means "a subject in that
      set, from a sender in that set". The first version appended each ``from:``
      as its own top-level clause and the caller joined with ``and``, so two
      senders produced ``contains(from,'x') and contains(from,'y')`` — a
      predicate no message can satisfy, i.e. a guaranteed zero.
    - **A free-text remainder RAISES.** Anything that is not an operator term,
      a paren or an OR/AND keyword cannot be expressed in ``$filter`` alongside
      the structured predicate, and dropping it widens the search to the whole
      mailbox. Silently widening is precisely the live W11.5 defect; a caller
      that needs free text must drop the structured params (so the query can go
      to ``$search``) or express the concept structurally.
    """
    q = (query or "").strip()
    if not q:
        return []

    subjects: list[str] = []
    senders: list[str] = []
    for m in _QUERY_OPERATOR_RE.finditer(q):
        value = m.group("quoted") if m.group("quoted") is not None else m.group("bare")
        if not value:
            continue
        if m.group("op").lower() == "subject":
            subjects.append(f"contains(subject,{_odata_str(value)})")
        else:
            senders.append(
                f"contains(from/emailAddress/address,{_odata_str(value)})")

    remainder = _QUERY_NOISE_RE.sub("", _QUERY_OPERATOR_RE.sub("", q))
    if remainder:
        raise ValueError(
            "Microsoft Graph cannot combine $filter with $search, so a query "
            "used alongside the structured fetch_messages parameters may only "
            "contain the portable subject:/from: operators. Free text "
            f"{remainder!r} (from query {query!r}) has no $filter form; "
            "dropping it would silently widen the search to the whole mailbox. "
            "Either express the concept with a structured parameter, or drop "
            "the structured parameters so the query can go to $search."
        )

    clauses: list[str] = []
    if subjects:
        clauses.append("(" + " or ".join(subjects) + ")")
    if senders:
        clauses.append("(" + " or ".join(senders) + ")")
    return clauses


#: ``folder_scope`` -> the Graph well-known mail folder to address, or None for
#: the mailbox-wide ``/messages`` collection. ``"default"`` and ``"anywhere"``
#: are both mailbox-wide on Graph (there is no spam/trash exclusion to express,
#: unlike Gmail's default). An unknown scope RAISES rather than falling through
#: to the whole mailbox — the point of the parameter is that a scope is never
#: silently wider than the caller asked for.
_GRAPH_SCOPES = {
    "default": None,
    "inbox": "inbox",
    "sent": "sentitems",
    "anywhere": None,
}


def _graph_scope_folder(folder_scope: str) -> str | None:
    try:
        return _GRAPH_SCOPES[folder_scope or "default"]
    except KeyError:
        raise ValueError(
            f"unknown folder_scope {folder_scope!r} — expected one of "
            f"{sorted(_GRAPH_SCOPES)}"
        ) from None


def _drop_excluded_senders(messages, exclude_from):
    """Enforce ``exclude_from`` on the RESULTS, because ``$filter`` cannot.

    Measured against the live tenant 2026-08-12. An internally-originated
    message survives ``not(contains(from/emailAddress/address,'<our domain>'))``
    even though reading it back reports exactly that address: Exchange stores
    the originator of internal mail as an X500/EX address
    (``/o=ExchangeLabs/ou=…/cn=Recipients/cn=…``) and resolves it to SMTP only
    on read, so the server-side ``contains`` is matching against a string that
    holds no domain at all. Neither ``from`` nor ``sender`` catches it, and
    combining both does not either — all three were tried:

        from only          -> 1 survives (want 0)
        sender only        -> 1 survives (want 0)
        from AND sender    -> 1 survives (want 0)

    This is not cosmetic. ``6-vendor-reports.py`` excludes the tenant's own
    domain and the monitoring domains so that our outbound mail and AlsoEnergy's
    telemetry never get classified as vendor-reported site issues — a leak there
    opens tickets that dispatch real vendors. The leak was latent until
    ``send_message`` began retaining sent copies, which put our own mail inside
    the scanned scope for the first time.

    The ``$filter`` clause is kept as a cheap pre-filter (it does exclude
    genuinely external senders server-side); this pass makes the protocol's
    promise true on the ones it misses. A page may therefore come back shorter
    than ``max_results`` — dropping messages the caller explicitly asked to
    exclude is the intent, not truncation.
    """
    domains = [d.strip().lower() for d in (exclude_from or []) if d and d.strip()]
    if not domains:
        return messages
    return [
        m for m in messages
        if not any(d in (m.from_ or "").lower() for d in domains)
    ]


def _graph_search(query: str) -> str | None:
    """A `query` string as Graph's ``$search`` wants it: quoted.

    Graph requires the whole KQL expression wrapped in double quotes —
    ``$search="subject:foo"``. The raw value was passed straight through, so
    Graph rejected even the operators the MailProvider protocol documents as the
    portable subset:

        400 BadRequest — Syntax error: character ':' is not valid at position 7
        in 'subject:W4.3 self-test'

    Verified live 2026-08-11: unquoted 400s, quoted returns the message.

    Note what this does NOT do: translate Gmail syntax. `from:` and `subject:`
    happen to be KQL operators too, so they survive; Gmail's `label:` and
    negation (`-label:x`) do not exist in KQL and will not work here. See the
    protocol docstring on `fetch_messages`.
    """
    q = (query or "").strip()
    if not q:
        return None
    if q.startswith('"') and q.endswith('"') and len(q) > 1:
        return q                      # already quoted — don't double-wrap
    return '"' + q.replace('"', '\\"') + '"'


class MicrosoftProvider(MailProvider):
    """MailProvider over Microsoft Graph for Microsoft 365 mail."""

    name = "office365"

    def __init__(
        self,
        *,
        token_credential: Any = None,
        client: Any = None,
        scopes: Optional[list[str]] = None,
        user_id: str = "",
        **kwargs: Any,
    ) -> None:
        self._token_credential = token_credential
        self._client = client
        self._scopes = scopes or ["https://graph.microsoft.com/.default"]
        # Empty -> /me, which requires a DELEGATED token. A client-credentials
        # deployment must name the mailbox: /users/{upn|id}. See _mailbox().
        self._user_id = (user_id or kwargs.get("mailbox") or "").strip()
        # Test seam + lazy REST access: ``http`` may be an injected session and
        # ``access_token`` a pre-minted token, so the delta walk is verifiable
        # without an Azure credential or the optional msgraph extra.
        self._extra = kwargs

    # ── Graph client (lazy) ─────────────────────────────────────────────────

    def _get_client(self):
        """Build (or reuse) the GraphServiceClient. Imported lazily."""
        if self._client is not None:
            return self._client
        from azure.identity import DefaultAzureCredential
        from msgraph import GraphServiceClient

        cred = self._token_credential or DefaultAzureCredential()
        self._client = GraphServiceClient(cred, self._scopes)
        return self._client

    def _mailbox(self, client=None):
        """The mailbox to operate on: ``/users/{id}`` or ``/me``.

        Every call here used ``client.me``, and `/me` **does not exist** for an
        app-only token — Graph answers
        ``400 /me request is only valid with delegated authentication flow``
        whatever permissions the app holds. Since this system authenticates
        Graph with client credentials, that made the whole Outlook path
        unusable; verified live on 2026-08-11 against the real tenant.

        This is the same defect fixed for OneDrive/SharePoint in the storage
        layer, and it survived here because that fix was applied to the one
        call site a test happened to reach instead of to the pattern.

        ``client.me`` is itself a ``UserItemRequestBuilder`` with the id set to
        a `/me` sentinel, so naming a user is a drop-in substitution — same
        class, same methods, same nested query-parameter types.
        """
        client = client or self._get_client()
        if self._user_id:
            return client.users.by_user_id(self._user_id)
        return client.me

    # ── Protocol ────────────────────────────────────────────────────────────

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
        # `hydrate` is accepted and ignored: Graph's message collection already
        # returns subject/from/date inline, so there is no per-message fetch to
        # skip. Only Gmail's list endpoint is id-only.
        del hydrate
        client = self._get_client()
        # in:sent / in:inbox are different COLLECTIONS on Graph
        # (/mailFolders/<id>/messages), not filters — branch on folder scope
        # before building the request (W11.4).
        mailbox = self._mailbox(client)
        folder_id = _graph_scope_folder(folder_scope)
        collection = (
            mailbox.mail_folders.by_mail_folder_id(folder_id).messages
            if folder_id else mailbox.messages
        )
        # Graph: page_token == OData nextLink. Query parameters go through
        # RequestConfiguration (the SDK does not accept invented kwargs).
        if page_token:
            page = _run(collection.with_url(page_token).get())
        else:
            # $filter and $search cannot be combined on this collection, and
            # the structured predicate (labels / date / attachment / sender)
            # is the exact one — so it wins over relevance search.
            structured_filter = _graph_mail_filter(
                labels=labels,
                exclude_labels=exclude_labels,
                newer_than_days=newer_than_days,
                has_attachments=has_attachments,
                exclude_from=exclude_from,
                after=after,
                before=before,
            )
            if structured_filter:
                # $filter and $search cannot be combined on Graph. When the
                # structured predicate is present, ride the portable query
                # operators (subject:/from:) inside the same $filter instead of
                # dropping them (which silently widened the search to the whole
                # mailbox — a live W11.5 find).
                extra = _graph_query_filter(query)
                if extra:
                    structured_filter = (
                        structured_filter + " and " + " and ".join(extra))
            query_params = collection.MessagesRequestBuilderGetQueryParameters(
                top=max_results,
                filter=structured_filter,
                search=None if structured_filter else _graph_search(query),
            )
            request_config = (
                collection.MessagesRequestBuilderGetRequestConfiguration(
                    query_parameters=query_params,
                )
            )
            page = _run(collection.get(request_configuration=request_config))
        msgs = [_to_message_safe(m) for m in page.value or []]
        msgs = _drop_excluded_senders(msgs, exclude_from)
        nxt = getattr(page, "odata_next_link", None)
        return MailSearchResult(messages=msgs, next_page_token=nxt)

    def fetch_attachments(self, message_id: str) -> list[MailAttachment]:
        client = self._get_client()
        try:
            page = _run(
                self._mailbox(client).messages.by_message_id(message_id).attachments.get()
            )
        except Exception:
            return []
        out: list[MailAttachment] = []
        for a in page.value or []:
            out.append(MailAttachment(
                filename=getattr(a, "name", "") or "attachment.bin",
                content=getattr(a, "content_bytes", b""),
                content_type=getattr(a, "content_type", "application/octet-stream"),
            ))
        return out

    @staticmethod
    def _build_message(to, subject, body, html_body=None, attachments=None,
                       from_addr=None, cc=None):
        """One Graph ``Message`` builder for send_message and create_draft.

        The two bodies were identical, so a fix to one could silently miss the
        other. Note what is NOT here: internal_subject(). The prefix belongs to
        send_message alone, which is what keeps "drafts are never prefixed"
        structural.

        Kiota bodies must be MODEL OBJECTS — a dict raises
        ``'dict' object has no attribute 'serialize'`` — and ``BodyType``
        members are Pascal-case (``Text``/``Html``); ``TEXT``/``HTML`` do not
        exist and raise ``AttributeError``.
        """
        from msgraph.generated.models.message import Message
        from msgraph.generated.models.recipient import Recipient
        from msgraph.generated.models.email_address import EmailAddress
        from msgraph.generated.models.item_body import ItemBody
        from msgraph.generated.models.body_type import BodyType
        from msgraph.generated.models.file_attachment import FileAttachment

        rcpt = to if isinstance(to, list) else [to]
        msg = Message()
        msg.subject = subject
        msg.body = ItemBody(
            content=html_body or body,
            content_type=BodyType.Html if html_body else BodyType.Text,
        )
        msg.to_recipients = [
            Recipient(email_address=EmailAddress(address=a)) for a in rcpt
        ]
        cc_list = clean_cc(cc, rcpt)
        if cc_list:
            msg.cc_recipients = [
                Recipient(email_address=EmailAddress(address=a)) for a in cc_list
            ]
        if from_addr:
            # `from_` — Graph's `from`, which is a reserved word in Python.
            msg.from_ = Recipient(email_address=EmailAddress(address=from_addr))
            # Reply-To = From, as on Gmail (see GmailProvider._build_raw): a
            # reply from the mailbox that owns the From alias must still go
            # to the alias. Graph wants the bare address and the name apart.
            from email.utils import parseaddr
            rt_name, rt_addr = parseaddr(from_addr)
            msg.reply_to = [Recipient(email_address=EmailAddress(
                address=rt_addr or from_addr, name=rt_name or None))]
        if attachments:
            atts = []
            for att in attachments:
                a = FileAttachment()
                a.name = att.filename
                a.content_type = att.content_type
                a.content_bytes = att.content
                atts.append(a)
            msg.attachments = atts
        return msg

    def send_message(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: Optional[str] = None,
        attachments: Optional[list[MailAttachment]] = None,
        from_addr: Optional[str] = None,
    ) -> str:
        """Send an email, plain or HTML.

        ``html_body`` (backlog W9.3): when provided, the message body is set
        with ``content_type=BodyType.Html`` (Pascal-case — ``TEXT``/``HTML``
        members do not exist and raise ``AttributeError``). A report built as
        HTML must not go out degraded to plain text.
        """
        # Hard rule (core/email_subject.py, CLAUDE.md): send == internal, to the
        # admin address, so it carries the internal subject prefix. Vendor mail
        # must go through create_draft, which never prefixes.
        from core.email_subject import internal_subject
        # S4: send is internal-only — the recipient must be a configured
        # admin/notification address or this raises.
        from core.mail_recipients import assert_recipient_allowed
        assert_recipient_allowed(to)
        subject = internal_subject(subject)
        client = self._get_client()
        from msgraph.generated.users.item.send_mail.send_mail_post_request_body import SendMailPostRequestBody

        msg = self._build_message(to, subject, body, html_body, attachments,
                                  from_addr)

        request_body = SendMailPostRequestBody()
        request_body.message = msg
        # Keep a copy in Sent Items. Graph's default for an app-only send is to
        # discard it, which made "what did this platform send?" answerable on
        # Gmail (which always retains sent mail) and unanswerable on Outlook —
        # a silent divergence between the two backends in the audit trail, not
        # merely a test inconvenience. It also left folder_scope='sent'
        # unprovable against real data: the sent-folder search could only be
        # asserted to return a list, never to find anything.
        request_body.save_to_sent_items = True
        # send_mail.post returns None on success — there is no id to return.
        _run(self._mailbox(client).send_mail.post(request_body))
        return ""

    # ── EmailClient parity methods (backlog W3.3) ───────────────────────────
    # All use the existing _run bridge (the msgraph SDK is fully async). The
    # hard rule mirrors GmailProvider and the legacy OutlookEmailClient:
    # internal_subject() is applied in send_message ONLY, never create_draft.

    def get_message(self, message_id: str, include_body: bool = False) -> MailMessage:
        client = self._get_client()
        try:
            m = _run(self._mailbox(client).messages.by_message_id(message_id).get())
        except Exception:
            return MailMessage(message_id=message_id)
        msg = _to_message_safe(m)
        if include_body:
            msg.body = _graph_body_text(m)
            msg.html_body = _graph_html_body(m)
        return msg

    def download_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> bytes:
        client = self._get_client()
        item = _run(
            self._mailbox(client).messages.by_message_id(message_id)
            .attachments.by_attachment_id(attachment_id).content.get()
        )
        if hasattr(item, "read"):
            return item.read()
        return item if isinstance(item, bytes) else b""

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
        """Save a draft, plain or HTML. Never calls internal_subject().

        ``html_body`` mirrors send_message: ``BodyType.Html`` (Pascal-case).
        A draft of an HTML report must not degrade to plain text.
        """
        # Deliberately NO internal_subject() — vendor drafts are never prefixed.
        client = self._get_client()
        msg = self._build_message(to, subject, body, html_body, attachments,
                                  from_addr, cc)

        created = _run(self._mailbox(client).messages.post(msg))
        mid = getattr(created, "id", "") or ""
        return MailDraft(draft_id=mid, message_id=mid, subject=subject)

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
        """Create the message, then send it. External: no prefix, no allowlist.

        ``send_mail`` returns nothing, so the message is created first to learn
        its ``conversationId`` (the portable thread id) and then sent; Graph
        keeps the Sent Items copy for a created-then-sent message.
        """
        client = self._get_client()
        msg = self._build_message(to, subject, body, html_body, attachments,
                                  from_addr, cc)
        box = self._mailbox(client)
        created = _run(box.messages.post(msg))
        mid = getattr(created, "id", "") or ""
        _run(box.messages.by_message_id(mid).send.post())
        return SentMail(message_id=mid,
                        thread_id=getattr(created, "conversation_id", "") or "",
                        subject=subject)

    def list_drafts(self, query: str = "", max_results: int = 50) -> list[MailDraft]:
        client = self._get_client()
        # A draft is just a message with isDraft=true. The SDK query params
        # accept $filter strings (Graph does not support Gmail's q= syntax).
        try:
            qparams = self._mailbox(client).messages.MessagesRequestBuilderGetQueryParameters(
                top=max_results,
                filter="isDraft eq true",
            )
            rconfig = self._mailbox(client).messages.MessagesRequestBuilderGetRequestConfiguration(
                query_parameters=qparams,
            )
            page = _run(self._mailbox(client).messages.get(request_configuration=rconfig))
        except Exception:
            return []
        out: list[MailDraft] = []
        for m in page.value or []:
            mid = getattr(m, "id", "") or ""
            out.append(MailDraft(
                draft_id=mid,
                message_id=mid,
                subject=getattr(m, "subject", "") or "",
            ))
        return out

    def delete_draft(self, draft_id: str) -> None:
        client = self._get_client()
        try:
            _run(self._mailbox(client).messages.by_message_id(draft_id).delete())
        except Exception:
            # idempotent delete: already gone is fine
            pass

    def list_labels(self) -> list[dict]:
        # Label <-> Graph CATEGORY (recorded decision). Categories are
        # free-form strings on a message; there is no distinct object type in
        # Graph v1.0. We surface the distinct categories seen on recent mail.
        client = self._get_client()
        seen: dict[str, str] = {}
        try:
            qparams = self._mailbox(client).messages.MessagesRequestBuilderGetQueryParameters(top=50)
            rconfig = self._mailbox(client).messages.MessagesRequestBuilderGetRequestConfiguration(
                query_parameters=qparams,
            )
            page = _run(self._mailbox(client).messages.get(request_configuration=rconfig))
            for m in page.value or []:
                for cat in (getattr(m, "categories", None) or []):
                    seen.setdefault(cat, cat)
        except Exception:
            pass
        return [{"id": cid, "name": cid} for cid in sorted(seen)]

    def create_label(self, name: str) -> dict:
        # Categories are free-form: "creating" one is just recording the name.
        return {"id": name, "name": name}

    def modify_message_labels(
        self,
        message_id: str,
        add_label_ids: list[str] | None = None,
        remove_label_ids: list[str] | None = None,
    ) -> None:
        # Patch message.categories (Graph's label<->category mapping).
        client = self._get_client()
        try:
            current = _run(self._mailbox(client).messages.by_message_id(message_id).get())
        except Exception:
            return
        cats = set(getattr(current, "categories", None) or [])
        if add_label_ids:
            cats.update(add_label_ids)
        if remove_label_ids:
            cats.difference_update(remove_label_ids)
        from msgraph.generated.models.message import Message
        patch = Message()
        patch.categories = sorted(cats)
        try:
            _run(self._mailbox(client).messages.by_message_id(message_id).patch(patch))
        except Exception:
            pass

    # ── Incremental sync ────────────────────────────────────────────────────

    def changes_since(self, cursor: str | None) -> MailChanges:
        """Folder delta for inbox + sentitems; the cursor is the deltaLink pair.

        Graph's delta is folder-scoped and returns ``@odata.nextLink`` pages
        ending in an ``@odata.deltaLink``. The delta link IS the cursor, so the
        cursor is a small JSON object holding one link per folder.

        Implemented over the Graph REST contract with ``requests`` rather than
        the SDK's generated ``delta`` builder: the SDK is an OPTIONAL extra
        here (imported lazily, absent on many hosts) and its delta builder
        shape has moved between releases. The REST contract — nextLink then
        deltaLink, 410 Gone on an expired token — is stable and testable.

        ``410 Gone`` means the delta token expired: ``reset=True`` and the
        CURRENT token, never an empty success. ``cursor=None`` initialises by
        walking one round and returning no messages.
        """
        if not self._user_id:
            raise RuntimeError(
                "changes_since needs a resolved mailbox: an app-only Graph "
                "token cannot use /me. Pass user_id/mailbox when constructing.")
        import json
        from urllib.parse import quote

        state: dict[str, str] = {}
        if cursor:
            try:
                parsed = json.loads(cursor)
                if isinstance(parsed, dict):
                    state = {str(k): str(v) for k, v in parsed.items()}
            except (ValueError, TypeError):
                state = {}

        initialising = not state
        token = self._access_token()
        ids: list[str] = []
        next_state: dict[str, str] = {}
        reset = False

        for folder in ("inbox", "sentitems"):
            link = "" if initialising else state.get(folder, "")
            url = link or (
                f"{_GRAPH_ROOT}/users/{quote(self._user_id)}"
                f"/mailFolders/{folder}/messages/delta")
            found, delta_link, gone = self._walk_delta(url, token)
            if gone:
                reset = True
                # Re-baseline this folder: one fresh walk from the top.
                found, delta_link, _ = self._walk_delta(
                    f"{_GRAPH_ROOT}/users/{quote(self._user_id)}"
                    f"/mailFolders/{folder}/messages/delta", token)
                found = []          # a re-baseline is not a backlog
            if initialising:
                found = []          # first poll establishes the cursor only
            for mid in found:
                if mid not in ids:
                    ids.append(mid)
            if delta_link:
                next_state[folder] = delta_link
            elif link:
                next_state[folder] = link

        return MailChanges(ids, json.dumps(next_state, sort_keys=True), reset=reset)

    # ── Graph REST helpers ──────────────────────────────────────────────────

    def _access_token(self) -> str:
        injected = self._extra.get("access_token")
        if injected:
            return str(injected)
        from azure.identity import DefaultAzureCredential
        cred = self._token_credential or DefaultAzureCredential()
        return cred.get_token("https://graph.microsoft.com/.default").token

    def _http(self):
        session = self._extra.get("http")
        if session is not None:
            return session
        import requests
        return requests.Session()

    def _walk_delta(self, url: str, token: str) -> tuple[list[str], str, bool]:
        """Follow nextLink to deltaLink. Returns (ids, delta_link, expired)."""
        ids: list[str] = []
        delta_link = ""
        pages = 0
        while url:
            resp = self._http().get(
                url, headers={"Authorization": f"Bearer {token}",
                              "Prefer": f"odata.maxpagesize={_DELTA_PAGE_SIZE}"},
                timeout=30)
            if getattr(resp, "status_code", 0) == 410:
                return [], "", True
            resp.raise_for_status()
            data = resp.json() or {}
            for message in data.get("value") or []:
                mid = (message or {}).get("id")
                if mid and mid not in ids:
                    ids.append(mid)
            if data.get("@odata.deltaLink"):
                delta_link = str(data["@odata.deltaLink"])
            url = data.get("@odata.nextLink") or ""
            pages += 1
            if pages > _DELTA_MAX_PAGES:
                raise RuntimeError(
                    f"Graph delta did not terminate after {_DELTA_MAX_PAGES} pages")
        return ids, delta_link, False

    def get_thread(self, thread_id: str) -> dict:
        # Graph has conversations (conversationId), not Gmail-style threads.
        # Return the messages sharing the conversation id. Per-message fields
        # mirror what the O&M thread scan reads on Gmail so callers (which the
        # handover W11 moved off Gmail's payload tree) can scan replies without
        # another provider-specific fetch. DO NOT swallow the exception: the
        # O&M recovery path keys on a 404/notFound to rediscover a stale draft
        # id — a silent {} would read as "no replies on this ticket".
        client = self._get_client()
        qparams = self._mailbox(client).messages.MessagesRequestBuilderGetQueryParameters(
            filter=f"conversationId eq {_odata_str(thread_id)}",
            top=50,
        )
        rconfig = self._mailbox(client).messages.MessagesRequestBuilderGetRequestConfiguration(
            query_parameters=qparams,
        )
        page = _run(self._mailbox(client).messages.get(request_configuration=rconfig))
        values = page.value or []
        if not values:
            # Graph answers a conversationId filter that matches nothing with a
            # perfectly successful 200 + empty collection. Gmail 404s. Without
            # this raise, W11.1's "never return {}" rule is satisfied in form
            # and broken in substance: the caller gets {"messages": []}, reads
            # it as "the vendor has not replied", and the recovery path that
            # keys on a not-found NEVER fires on this backend.
            raise MailThreadNotFound(thread_id, provider=self.name)
        return {
            "id": thread_id,
            "messages": [
                {
                    "id": getattr(m, "id", ""),
                    "subject": getattr(m, "subject", "") or "",
                    "from": _graph_from(m),
                    "date": _graph_date(m),
                    "body": _graph_body_text(m),
                    "has_attachments": bool(getattr(m, "has_attachments", False)),
                    "conversationId": thread_id,
                }
                for m in values
            ],
        }

    def close(self) -> None:
        # GraphServiceClient does not hold an ephemeral resource to release.
        return None


def _graph_from(m):
    """Best-effort From address for a Graph message model."""
    try:
        ea = getattr(getattr(m, "from_", None), "email_address", None)
        return ea.address if ea and getattr(ea, "address", "") else ""
    except Exception:
        return ""


def _graph_date(m):
    """Best-effort ISO date for a Graph message model."""
    try:
        dt = getattr(m, "received_date_time", None)
        return str(dt) if dt else ""
    except Exception:
        return ""


def _html_to_text(html: str) -> str:
    """Strip HTML to plain text — used where only body content is needed."""
    if not html:
        return ""
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text).strip()


def _graph_html_body(m) -> str:
    """The RAW html source of a Graph message, or "" when it is a text message.

    The counterpart of ``_gmail_html_body``: the O&M brief and Format B parsers
    run an HTML *table* parse first and only fall back to text, so a provider
    that never surfaces the markup silently takes the weaker path.
    """
    try:
        body = getattr(m, "body", None)
        if body is None:
            return ""
        if "html" not in str(getattr(body, "content_type", "") or "").lower():
            return ""
        return getattr(body, "content", "") or ""
    except Exception:
        return ""


def _graph_body_text(m):
    """Best-effort plain-text body for a Graph message model.

    Graph gives a flat ``ItemBody`` (content + content_type). Prefer
    ``BodyType.Text`` content; fall back to stripped HTML when the message was
    sent as HTML-only, mirroring GmailProvider's decode_body fallback.
    """
    try:
        body = getattr(m, "body", None)
        if body is None:
            return ""
        content = getattr(body, "content", "") or ""
        content_type = str(getattr(body, "content_type", "") or "")
        if "html" in content_type.lower():
            return _html_to_text(content)
        return content
    except Exception:
        return ""


def _to_message_safe(m):
    """Map a Graph message model to a provider-neutral MailMessage."""
    try:
        to_ = [
            e.address
            for r in (m.to_recipients or [])
            for e in [getattr(r, "email_address", None)]
            if e and getattr(e, "address", None)
        ]
        return MailMessage(
            message_id=getattr(m, "id", "") or "",
            subject=getattr(m, "subject", "") or "",
            from_=getattr(getattr(m, "from_", None) or None, "email_address",
                          None).address
            if getattr(getattr(m, "from_", None), "email_address", None)
            else "",
            to=to_,
            date=str(getattr(m, "received_date_time", "")) if getattr(m, "received_date_time", None) else None,
            # conversationId IS Graph's thread id. Carrying it as a first-class
            # field is what makes O&M thread recovery work here: the callers
            # used to read raw["threadId"], and `raw` on this backend is
            # additional_data, which never contains it — so recovery returned
            # None on every Outlook run.
            thread_id=getattr(m, "conversation_id", "") or "",
            has_attachments=bool(getattr(m, "has_attachments", False)),
            raw=getattr(m, "additional_data", {}) or {},
        )
    except Exception:
        return MailMessage(message_id=getattr(m, "id", "") or "")


__all__ = ["MicrosoftProvider"]