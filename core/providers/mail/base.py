"""MailProvider protocol — provider-neutral mail operations.

The Gmail REST API and Microsoft Graph expose different shapes for the same
concepts. This protocol normalizes to a small, durable core that the existing
SIPP flows (AP fetch, PP/invoice email, status summaries) actually use:

  - fetch_messages: list messages that match a provider query (with pagination)
  - fetch_attachments: download attachments from a message
  - send_message: send a simple email (subject / body / to)
  - search: text search on subject/from/body

Extended (2026-08-10, backlog W3) to reach EmailClient parity so the legacy
core/providers/email/ clients can migrate onto this protocol: drafts, labels,
threads, message fetch and per-attachment download.

Every provider surfaces these as plain dicts/lists so the application layer
never learns provider SDK types. Provider SDK imports happen lazily inside each
implementation.

Label mapping decision (recorded — this is exactly the kind of decision that
rots silently):
  Gmail labels are many-to-many; Graph gives a message ONE folder plus MANY
  categories. The correct mapping is therefore:
      Gmail label  <->  Graph category
  NOT Gmail label <-> Graph folder.
  Folders are a single-navigation concept on both sides; mapping labels to
  folders would collapse many labels into one position. Implementations must
  translate to/from Graph categories (message.categories) and Gmail labels
  (gmail.users().messages().modify(labelIds=...)).
"""
from __future__ import annotations

import re

import abc
from dataclasses import dataclass, field
from typing import Any



def clean_cc(cc: "str | list[str] | None", to: "str | list[str] | None" = None) -> list[str]:
    """Normalise a Cc argument to a clean list of addresses.

    Accepts None, one address, a comma/semicolon-separated string, or a list.
    Blank entries are dropped, duplicates collapse case-insensitively (the first
    spelling wins), and anything already in ``to`` is removed so the same person
    is not both To and Cc. One definition so the Gmail and Graph providers cannot
    drift on what a "Cc" means.
    """
    def _split(v) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            v = re.split(r"[;,]", v)
        return [str(a).strip() for a in v if a and str(a).strip()]

    in_to = {a.lower() for a in _split(to)}
    out: list[str] = []
    seen: set[str] = set()
    for addr in _split(cc):
        key = addr.lower()
        if key in seen or key in in_to:
            continue
        seen.add(key)
        out.append(addr)
    return out

class MailThreadNotFound(Exception):
    """A thread/conversation id resolved to nothing.

    Raised by ``get_thread`` so a stale id is a recoverable EXCEPTION on every
    backend, not an empty dict. Gmail's own API 404s a missing thread; Graph
    answers a ``conversationId eq '...'`` filter that matches nothing with a
    perfectly successful ``200`` and an empty collection, so the not-found
    signal has to be manufactured or it is lost.

    The message text deliberately contains ``404`` and ``notFound``: the O&M
    recovery paths (``3-dispatch.py::_live_thread``,
    ``4-monitor-threads.py::scan_thread``) pattern-match the error string, and
    a not-found that does not carry those tokens is skipped as an unexpected
    error and never recovered.
    """

    def __init__(self, thread_id: str, provider: str = ""):
        self.thread_id = thread_id
        self.provider = provider
        super().__init__(
            f"404 notFound: no messages for thread/conversation {thread_id!r}"
            + (f" on {provider}" if provider else "")
            + " — the stored id is stale (a sent draft mints a new id) and the "
              "caller should re-discover it by subject."
        )


@dataclass
class MailAttachment:
    """A downloaded attachment, provider-agnostic."""

    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


@dataclass
class MailMessage:
    """A minimal, provider-neutral message model.

    ``body`` is the message's PLAIN TEXT with its line structure INTACT.
    Newlines are load-bearing, not cosmetic: ``6-vendor-reports.py``'s
    ``_strip_quoted`` walks ``splitlines()`` to drop the quoted history, and
    ``1-parse-alsoEnergy.py``'s brief parser splits rows on ``\\n`` and columns
    on ``\\t``/runs of spaces. A provider that normalises whitespace collapses
    every message to one line, and both parsers silently degrade to a no-op —
    the quote block reaches the classifier as if it were a fresh report, and
    the brief parses zero rows. Providers MUST NOT ``re.sub(r"\\s+", " ")`` the
    plain-text body (W11 review, 2026-08-12).

    ``html_body`` is the message's raw HTML source when it has an HTML part,
    empty otherwise. It exists for the same reason: the O&M brief and Format B
    parsers try an HTML *table* parse first ("more reliable structure") and
    only fall back to text. Returning "" unconditionally does not fail — it
    silently takes the weaker path.

    ``thread_id`` is the provider's conversation identifier (Gmail
    ``threadId``, Graph ``conversationId``). It is a first-class field
    because the O&M thread-recovery path needs it on BOTH backends, and
    reading it out of ``raw`` is Gmail-only by construction.
    """

    message_id: str
    subject: str = ""
    from_: str = ""
    to: list[str] = field(default_factory=list)
    date: str | None = None
    body: str = ""
    html_body: str = ""
    thread_id: str = ""
    has_attachments: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class MailSearchResult:
    """A page of search results."""

    messages: list[MailMessage]
    next_page_token: str | None = None


@dataclass
class MailDraft:
    """A saved draft, provider-agnostic."""

    draft_id: str
    message_id: str = ""
    subject: str = ""


@dataclass
class SentMail:
    """An external message that LEFT the mailbox (see ``send_external``).

    ``thread_id`` is the portable conversation id (Gmail ``threadId``, Graph
    ``conversationId``) — a real one, unlike a fresh draft's, so the O&M thread
    monitor can read the vendor's reply without any draft-id recovery.
    """

    message_id: str
    thread_id: str = ""
    subject: str = ""


@dataclass
class MailChanges:
    """What changed in a mailbox since a cursor.

    ``reset=True`` is NOT "nothing new": it means the cursor expired and the
    caller must run a bounded fallback scan. Treating the two the same is how a
    silently stale mailbox reads as a quiet one (CLAUDE.md).
    """

    message_ids: list[str] = field(default_factory=list)
    next_cursor: str = ""
    reset: bool = False



class MailProvider(abc.ABC):
    """Abstract mail provider. All methods are idempotent reads or sends."""

    name: str = "base"

    # ── Fetch ───────────────────────────────────────────────────────────────

    @abc.abstractmethod
    def fetch_messages(
        self,
        query: str = "",
        max_results: int = 50,
        page_token: str | None = None,
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        hydrate: bool = True,
        newer_than_days: int | None = None,
        has_attachments: bool | None = None,
        exclude_from: list[str] | None = None,
        folder_scope: str = "default",
        after: str | None = None,
        before: str | None = None,
    ) -> MailSearchResult:
        """Return messages matching ``query`` (provider-native query syntax).

        ``hydrate=False`` asks for identity only — ``message_id`` plus whatever
        the list response itself carried (on Gmail, ``raw["threadId"]``) — and
        leaves subject/from/date empty. Gmail's list endpoint returns bare ids,
        so hydrating means one extra ``messages.get`` PER MESSAGE: a caller that
        wanted ids and thread ids and then fetched each full message was paying
        for three round trips per message instead of two. On the O&M alert scan
        (``max_results=200``) that is 200 avoidable sequential requests on the
        daily run. Providers whose list response is already complete (Graph)
        ignore the flag.

        ``query`` is provider-native and only PARTLY portable. Verified against
        both backends on 2026-08-11:

        =================  ======  =======================================
        operator           Gmail   Microsoft Graph
        =================  ======  =======================================
        ``from:addr``      yes     yes (KQL)
        ``subject:text``   yes     yes (KQL)
        plain text         yes     yes
        ``label:x``        yes     **no** — Graph has categories, not labels
        ``-label:x``       yes     **no** — KQL has no leading-minus negation
        ``is:unread``      yes     **no** — use ``isRead`` via ``$filter``
        =================  ======  =======================================

        So ``from:``/``subject:``/plain text are genuinely shared; anything
        label-shaped is not — which is why a work queue must use the structured
        ``labels``/``exclude_labels`` arguments below rather than a query string.
        `modules/ap-checker/scripts/step1_fetch.py` does exactly that and runs on
        both backends (verified live 2026-08-11).

        The earlier wording here claimed a shared subset that had never been
        tested, and even ``subject:`` failed on Graph because the ``$search``
        value was passed unquoted (fixed in ``_graph_search``).

        ``labels`` / ``exclude_labels`` are the PORTABLE way to express a work
        queue, and the reason they exist. "Everything tagged X that is not yet
        tagged X/Completed" is the shape every intake agent needs, and it cannot
        be written as one query string that both backends understand: Gmail
        spells it ``label:X -label:X/Completed``; Graph has no ``label:`` and no
        leading-minus negation, and needs an OData ``$filter`` over
        ``categories``. Passing the structured lists lets each provider compile
        its own dialect, so callers stay provider-neutral.

        Combining ``query`` with ``labels`` is allowed; each provider merges
        them natively.

        ``newer_than_days`` / ``has_attachments`` / ``exclude_from`` /
        ``after`` / ``before`` are the same idea as ``labels``: concepts the
        O&M and PPA scripts used to spell with Gmail-only operators
        (``newer_than:Nd``, ``has:attachment``, ``-from:``, ``after:``,
        ``before:``), which returned zero rows in silence on Graph. Each
        provider compiles them into its own dialect.

        ``folder_scope`` names the collection to search. The four accepted
        values are exact, and an unrecognised one is an ERROR, never a silent
        widening to the whole mailbox:

        ===============  ==========================  ==========================
        folder_scope     Gmail                       Microsoft Graph
        ===============  ==========================  ==========================
        ``"default"``    no operator (all mail       ``/messages``
                         except spam/trash)          (all folders)
        ``"inbox"``      ``in:inbox``                ``/mailFolders/inbox``
        ``"sent"``       ``in:sent``                 ``/mailFolders/sentitems``
        ``"anywhere"``   ``in:anywhere`` (incl.      ``/messages``
                         spam/trash)                 (all folders)
        ===============  ==========================  ==========================

        The default is ``"default"`` and NOT ``"inbox"``: neither backend
        scoped to the inbox under the old default name, so a caller reading the
        signature was told something untrue about where its search ran.

        **Free text cannot ride along with the structured parameters on
        Graph.** ``$filter`` and ``$search`` cannot be combined on the message
        collection, so when any structured parameter is set the ``query`` must
        consist only of the portable ``subject:``/``from:`` operators (which
        compile into the same ``$filter``). A free-text remainder raises rather
        than being dropped — dropping it widens the search to the entire
        mailbox, which is how a subject-scoped PPA search silently became
        "the newest message in the mailbox" (found live, W11.5).
        """

    @abc.abstractmethod
    def fetch_attachments(self, message_id: str) -> list[MailAttachment]:
        """Download all attachments for a message."""

    @abc.abstractmethod
    def send_message(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: str | None = None,
        attachments: list[MailAttachment] | None = None,
        from_addr: str | None = None,
    ) -> str:
        """Send an email. Returns the provider message id.

        ``html_body`` (backlog W9.3): when provided, the message is sent as a
        ``multipart/alternative`` (plain + html). This fixes a live regression
        where two senders built a full HTML MIME and then discarded it at
        ``send_message(body=plain_body)`` — reports had gone out as plain text
        since W3.5. HTML support is part of the protocol, not a follow-up.

        ``from_addr``: the From header. Omit it and the message is from the
        authenticated mailbox, which is the normal case — both backends reject
        a From that is neither the authenticated user nor one of its aliases.
        It exists because every migrated sender used to set one from config
        (``notifications.summary_from``, ``email.oauth_account``, ``FROM_EMAIL``)
        and hand-built MIME to do it; routing through the protocol dropped the
        header silently, leaving those config keys read but unused.
        """

    @abc.abstractmethod
    def close(self) -> None:
        """Release any resources (no-op for stateless providers)."""

    # ── EmailClient-parity methods (added 2026-08-10, backlog W3) ────────────
    # These are introduced as concrete defaults so the protocol extension lands
    # as an independently shippable commit. Providers that support a method
    # override it; drafts/labels/threads default to a loud NotImplementedError
    # so a provider cannot silently "succeed" at doing nothing.

    def get_message(self, message_id: str, include_body: bool = False) -> MailMessage:
        """Fetch a message's metadata (and optionally its body text).

        ``include_body=False`` returns headers/from/date only — the cheap
        fetch on both backends (Gmail's metadata format, Graph's default
        list shape). ``include_body=True`` additionally populates BOTH
        ``MailMessage.body`` (plain text, **line structure preserved**) and
        ``MailMessage.html_body`` (raw HTML when the message has an HTML
        part), so a caller can read a message's text WITHOUT Gmail's
        ``payload.parts`` tree and still reach the HTML for a table parse.
        The O&M scripts moved onto this in W11.3; ``get_full_message``
        remains a Gmail-only raw-payload method and stays loud.

        Returning only ``body``, and returning it whitespace-normalised, is
        not a lesser version of this contract — it is a silent break of two
        line-based parsers. See ``MailMessage``.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement get_message()")

    def get_full_message(self, message_id: str) -> dict:
        """The provider's RAW message payload — parts, headers, attachment ids.

        Declared here so the gap is visible rather than latent. Three O&M
        scripts parse Gmail's ``payload.parts`` / ``payload.headers`` structure
        directly, which is a Gmail shape with no Graph equivalent: Graph gives
        a flat ``body`` plus a separate attachments collection, so a caller
        walking ``parts`` cannot be made to work by renaming keys.

        It lived only on ``GmailProvider``, so flipping ``mail_provider`` to
        office365 met a bare ``AttributeError`` naming a method the protocol
        never mentioned. It is now the ONLY Gmail-only dependency left in an
        agent path — the AP queue's ``label:`` string, which used to be the other
        one, became the structured ``labels``/``exclude_labels`` arguments and is
        portable. This reports itself the way that one should have: loudly,
        naming the provider.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement get_full_message(). "
            "It returns Gmail's raw payload structure (payload.parts / "
            "payload.headers), which Microsoft Graph has no equivalent for — "
            "callers that walk those parts are Gmail-only until rewritten "
            "against get_message()/fetch_attachments()."
        )

    def list_messages(self, query: str, max_results: int = 50) -> list[dict]:
        """Search messages and return stubs ``[{message_id, subject, from_}]``.

        Default implements over ``fetch_messages`` so providers only need the
        abstract core; providers with a cheaper list stub may override.
        """
        result = self.fetch_messages(query=query, max_results=max_results)
        return [
            {"message_id": m.message_id, "subject": m.subject, "from_": m.from_}
            for m in result.messages
        ]

    def download_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> bytes:
        """Download a single attachment's bytes by id."""
        raise NotImplementedError(
            f"{type(self).__name__} does not implement download_attachment()")

    # ── Send / drafts ───────────────────────────────────────────────────────

    def create_draft(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: str | None = None,
        attachments: list[MailAttachment] | None = None,
        from_addr: str | None = None,
        cc: str | list[str] | None = None,
    ) -> MailDraft:
        """Save an email as a draft. Returns the draft.

        ``cc`` (2026-11-03): copied recipients. The parameter did not exist, so
        the PPA invoice drafts — which computed a Cc list from
        ``llc-email-config.json`` and handed it to the old EmailClient — went out
        with an EMPTY Cc from the W3 migration (08-10) until this fix, with no
        error anywhere. ``send_message`` deliberately has NO ``cc``: a send is
        internal-only to the admin allowlist (``assert_recipient_allowed`` checks
        ``to``), and a Cc on a send would be a recipient that check never sees.
        Drafts are reviewed by a human before anything leaves.

        Vendor/offtaker mail is a draft or a ``send_external`` according to
        ``core.outbound_mail`` config (2026-12-08; it was drafts-only before).
        Only the admin address goes through ``send_message``. ``html_body`` is
        honored exactly like send_message — a draft of an HTML report must not
        degrade to plain text either.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement create_draft()")

    def list_drafts(self, query: str = "", max_results: int = 50) -> list[MailDraft]:
        """List drafts matching a query."""
        raise NotImplementedError(f"{type(self).__name__} does not implement list_drafts()")

    def delete_draft(self, draft_id: str) -> None:
        """Delete a draft by ID."""
        raise NotImplementedError(f"{type(self).__name__} does not implement delete_draft()")

    def send_external(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html_body: str | None = None,
        attachments: list[MailAttachment] | None = None,
        from_addr: str | None = None,
        cc: str | list[str] | None = None,
    ) -> SentMail:
        """Send to a vendor or offtaker WITHOUT a human review step.

        Added 2026-12-08, when the tenant moved O&M ticket mail and PPA
        invoices from reviewed drafts to automatic sending. It is deliberately
        a different method from ``send_message``, which stays internal-only:

        - no ``internal_subject()`` prefix — the recipient is outside;
        - no admin allowlist — the recipient is outside by definition;
        - ``cc`` supported (PPA invoices copy internal addresses);
        - returns the real conversation id, so threads need no recovery.

        Callers decide send-vs-draft through ``core.outbound_mail`` (per-flow
        config, default draft) and record intent first through
        ``core.db_items.deliver_once`` / their own ledger, exactly as for a
        draft: a sent email cannot be taken back, so a crash between the send
        and the bookkeeping must be detectable and never re-sent.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement send_external()")

    def find_draft(self, subject_contains: str) -> MailDraft | None:
        """Return first draft whose subject contains the string, or None."""
        for draft in self.list_drafts():
            if subject_contains.lower() in draft.subject.lower():
                return draft
        return None

    # ── Labels ──────────────────────────────────────────────────────────────
    # Gmail label <-> Graph category (see module docstring for the decision).
    # Mirror EmailClient's own design: concrete defaults, no-op except where a
    # provider supports the concept.
    #
    # WHY these stay silent no-ops on the base (deliberate, audited W11.1):
    # labels do NOT carry the same silent-corruption risk as threads. A thread
    # that returns {} reads as "empty", which the O&M monitor then acts on as
    # if nothing happened. A label query returning [] reads as "no such label"
    # — which is a truthful answer for a backend that does not implement the
    # concept, and every label caller in the repo branches on the empty result
    # as "nothing to do" rather than stealing recovery logic from an exception.
    # Both concrete providers (Gmail, Graph) override all three methods, so
    # these defaults are only reachable by a hypothetical third provider that
    # chooses not to. For such a provider, "no labels" IS the honest answer;
    # a loud raise would force a label-capable implementation to exist where
    # none is needed. The one rule that holds: if a backend claims to support
    # labels, it MUST override all three together — a partial override would
    # silently drop add/remove operations.

    def list_labels(self) -> list[dict]:
        """Return label dicts [{id, name}]. Graph: categories.

        Base no-op: a backend without a label concept truthfully has no labels.
        """
        return []

    def create_label(self, name: str) -> dict:
        """Create a label/category. Returns {id, name}.

        Base no-op: mirrors ``list_labels`` — a backend without a label concept
        cannot create one, and returning an empty dict is the truthful result
        (the label was not created). Override all three label methods together.
        """
        return {}

    def modify_message_labels(
        self,
        message_id: str,
        add_label_ids: list[str] | None = None,
        remove_label_ids: list[str] | None = None,
    ) -> None:
        """Add/remove labels (Gmail) / categories (Graph) on a message.

        Base no-op: a backend without a label concept has nothing to modify.
        Override all three label methods together.
        """
        pass

    # ── Threads ─────────────────────────────────────────────────────────────

    def changes_since(self, cursor: str | None) -> "MailChanges":
        """What changed in the mailbox since ``cursor`` (incremental sync).

        The case agent wakes on new mail; polling a whole mailbox every 15
        minutes would re-read everything, every time. Gmail's
        ``users.history.list`` and Graph's folder delta give "what changed
        since X" cheaply.

        Contract:

        * ``cursor=None`` initialises the cursor and returns NO messages (the
          first poll is a starting point, not a backlog).
        * an EXPIRED cursor returns ``reset=True`` with the CURRENT cursor —
          never an empty, successful-looking result. The caller then runs a
          bounded fallback scan; ``agent_runs`` idempotency skips messages it
          already handled.
        * SENT mail is included: an operator reply on a thread is a case event.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement changes_since(). "
            "A silent empty result would read as 'no new mail' and starve the "
            "case agent; callers must be able to tell the two apart."
        )

    def get_thread(self, thread_id: str) -> dict:
        """Get a thread's details. Returns raw provider dict.

        Deliberately NOT a ``return {}`` no-op. A silent ``{}`` is
        indistinguishable from "this thread has no messages", and the O&M
        recovery paths key on an EXCEPTION to rediscover a stale thread id
        (a stored draft id changes when the draft is sent — see
        ``3-dispatch.py::_live_thread`` and ``4-monitor-threads.py::scan_thread``,
        both of which check ``"404" in str(e)``). ``{}`` therefore reads as
        "vendor has not replied" and an unrecoverable thread is never recovered,
        ever. A provider that genuinely has no thread concept must raise, loud
        and naming itself, exactly like ``get_full_message`` does.
        An implementation must ALSO raise ``MailThreadNotFound`` when the id
        resolves to no messages. Raising only on a transport error is half the
        fix: Gmail 404s a missing thread, but Graph answers a conversation
        filter that matches nothing with ``200`` and an empty list, so on that
        backend "the thread is gone" arrives as a successful empty response
        and the ``{}``-shaped bug survives under a different spelling.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement get_thread(). "
            "A silent return {} would be indistinguishable from an empty thread "
            "and would silently break the O&M thread-recovery path, which keys "
            "on the 404 exception to rediscover a stale draft id."
        )

    def __enter__(self) -> "MailProvider":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# Re-export for convenience so callers use MailProvider + MailMessage only.
__all__ = [
    "MailProvider",
    "MailMessage",
    "MailAttachment",
    "MailSearchResult",
    "MailDraft",
]