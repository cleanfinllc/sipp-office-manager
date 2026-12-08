# Mail Providers — Multi-Backend Mail Architecture (Gmail / Office365)

> Audience: AI coding agents working on this repo. Every claim below carries a
> `file:line` anchor or a pinning test name — verify against those before
> assuming this document is current. Config values shown here are placeholders
> (`CHANGE_ME` style); real tenant identity lives in `config/local/` and is
> never written in docs or source.

## What this layer is

One deployment runs exactly ONE mail backend — Gmail or Microsoft 365
(Outlook via Microsoft Graph) — selected by `config/tenant.json ->
mail_provider` (`core/providers/mail/factory.py:1-42`). Every agent that
touches mail (AP intake, O&M dispatch/threads, PPA invoicing, cash reports,
entity calendar, file renamer) asks the factory for a provider with
`get_mail_provider(purpose=...)` and never names a backend. The provider
returns provider-neutral types only (`MailMessage`, `MailAttachment`,
`MailDraft`, `MailSearchResult` — `core/providers/mail/base.py:65-127`), so
application code never imports googleapiclient or msgraph. Structured
`fetch_messages` parameters (labels, dates, attachments, sender excludes,
folder scope) are compiled by each provider into its own query dialect;
anything a backend cannot express RAISES rather than silently widening or
narrowing the search. Sending is asymmetric by design: `send_message` is
internal-only and prefixes the subject; vendor/offtaker mail is always
`create_draft`, which never prefixes and never sends.

```mermaid
flowchart LR
    A["Agent script<br/>(purpose = ap / om / ar / cash /<br/>invoicing / file-renamer)"] --> F["factory.get_mail_provider(purpose)<br/>factory.py:167"]
    F -->|"tenant.json mail_provider<br/>(or $SIPP_MAIL_PROVIDER)"| SW{backend?}
    SW -->|gmail| G["GmailProvider<br/>credential = token-&lt;purpose&gt;.json<br/>(delegation: impersonated subject)"]
    SW -->|office365| M["MicrosoftProvider<br/>mailbox = /users/{upn}<br/>(mail_mailboxes[purpose])"]
    G --> GA["Gmail REST API<br/>query dialect: label: / -label: /<br/>newer_than: / in:sent ..."]
    M --> MA["Microsoft Graph<br/>OData $filter over categories,<br/>receivedDateTime, hasAttachments ..."]
    GA & MA --> N["MailMessage / MailDraft /<br/>MailSearchResult (base.py:65-127)"]
    N --> A
```

---

## 1. Provider selection

### 1.1 The backend switch

`factory.mail_provider_name()` (`core/providers/mail/factory.py:74-110`):

| Priority | Source | Notes |
|---|---|---|
| 1 | `$SIPP_MAIL_PROVIDER` env var | Exists because `config/` is bind-mounted into live containers — editing config changes the running stack mid-flight (`factory.py:83-88`). Invalid value RAISES (`factory.py:96-99`), pinned by `test_an_invalid_env_override_raises_rather_than_falling_back`. |
| 2 | `config/tenant.json -> mail_provider` | Invalid value raises (`factory.py:106-109`), never silently degrades to the default. |
| 3 | `"gmail"` (default) | `factory.py:103`. |

Aliases accepted at either level (`factory.py:56-63`): `gmail`/`google` →
`gmail`; `outlook`/`office365`/`m365`/`graph` → `office365`.

**Callers NEVER pass a provider name** (`factory.py:39-41`, CLAUDE.md "One
mail backend per deployment"). A literal name makes the tenant switch a no-op.
`test_no_consumer_pins_a_provider_name` in
`tests/unit/test_mail_provider_selection.py` sweeps a DERIVED list of every
consumer file (`_consumers()`, line 59) — the list is discovered, not
hand-written, because a hand-written five-file list went stale when W9.4 added
ten more consumers.

### 1.2 Purpose → mailbox routing (per backend)

`purpose` names the FLOW (`"ap"`, `"om"`, `"ar"`, `"cash"`, `"invoicing"`,
`"file-renamer"` — `factory.py:174-177`). Both backends honour it, by
different routes (`factory.py:19-28`):

| Backend | How purpose reaches the mailbox | Code path |
|---|---|---|
| office365 | The mailbox address IS the principal: `/users/{upn}`. Resolved from `tenant.json -> mail_mailboxes[purpose]` and REQUIRED — an app-only Graph token has no `/me` (`400 /me request is only valid with delegated authentication flow`). Missing mailbox raises at construction (`factory.py:216-223`). | `MicrosoftProvider._mailbox` (`microsoft_provider.py:349-370`) |
| gmail | The mailbox follows the CREDENTIAL. Under OAuth, `credentials/token-<purpose>.json`; under domain-wide delegation the impersonated subject is resolved from the explicit `purpose` (or, as fallback, from the token FILENAME via `purpose_from_token_name` — `google_delegation.py:80-82`). | `GmailProvider._get_service` (`gmail_provider.py:79-87`); factory injects both token path and purpose (`factory.py:197-209`) |

**One mailbox resolver, not two.** `factory.mail_mailbox_for` delegates to
`core.google_delegation.mailbox_for_purpose` (`factory.py:130-134`) — the same
function, not a mirror. Resolution order
(`core/google_delegation.py:102-148`):

1. `tenant.json -> mail_mailboxes[purpose]` (W9, backend-neutral)
2. `tenant.json -> gmail_delegated_users[purpose]` (pre-W9)
3. `$GMAIL_DELEGATED_USER`
4. `tenant.json -> mail_mailbox` (default)
5. `tenant.json -> gmail_delegated_user` (pre-W9 default)
6. company-profile sender (`gmail.from_email` → `admin_email`)

While the factory read only the `mail_*` keys and the delegation module only
the `gmail_*` keys, setting the documented `mail_mailboxes` on a Gmail tenant
did nothing at all (`google_delegation.py:113-119`). Pinned by
`test_mailbox_resolution_is_shared_with_gmail_delegation` and
`test_w9_keys_win_where_both_are_configured`.

An **unknown purpose falls back to the default mailbox**, never to another
backend (`factory.py:41`, `test_unknown_purpose_falls_back_not_to_another_backend`).

### 1.3 Token path resolution (Gmail only)

`factory.mail_token_path_for(purpose, fallbacks)` (`factory.py:137-164`):

```
credentials/token-<purpose>.json  →  each fallback purpose in turn  →  credentials/credentials.json  →  None
```

- **Never hand-roll this lookup.** The factory originally dropped `purpose` on
  the Gmail branch; thirteen callers copied the four-line lookup and two
  omitted it — under delegation that read the DEFAULT mailbox, and under plain
  OAuth `build("gmail", "v1", credentials=None)` fell through to ambient
  application-default credentials with no Gmail scope, failing only at the
  first API call (`factory.py:30-37`). Pinned by
  `test_no_consumer_hand_rolls_the_token_lookup`.
- `token_fallbacks` keeps the one legitimate borrow declarative:
  cash-management falls back to the `om` token
  (`factory.py:146-148`, `test_token_fallbacks_borrow_another_purposes_token`).
- Under `gmail_auth: "service_account"` (tenant.json) there are NO token files
  — delegation mints tokens per call (`gmail_provider.py:81-87`,
  `google_delegation.py:156-183`). A missing `credentials/token-*.json` is the
  expected state, not an error. The explicit `purpose` kwarg wins over
  filename inference
  (`test_delegation_prefers_the_explicit_purpose_over_the_token_filename`).
- Gmail IGNORES a `mailbox` kwarg rather than swallowing it into `**kwargs`
  where it would read as configured-and-honoured (`factory.py:205-208`,
  `test_gmail_ignores_a_mailbox_kwarg_rather_than_swallowing_it`).

The infra health check follows the same switch — it probes the Gmail token on
a gmail tenant and the Graph mailbox on an office365 tenant, per purpose
(`tests/unit/test_infra_check_mail_backend.py`).

---

## 2. The MailMessage contract

`core/providers/mail/base.py:75-109`. Every field with its portability
semantics:

| Field | Type | Semantics |
|---|---|---|
| `message_id` | `str` | Provider-native message id. Always present. |
| `subject` | `str` | Empty on unhydrated fetches. Read case-insensitively from headers on Gmail (`_headers`, `gmail_provider.py:670-692`) — a case-sensitive lookup silently missed the platform's OWN sent mail (senders wrote lowercase header names, Gmail stores them verbatim). Pinned by `test_sent_headers_use_canonical_casing` / `test_headers_are_read_case_insensitively` (`tests/unit/test_mail_html_body.py`). |
| `from_` | `str` | Bare sender address (best-effort on Graph — `_graph_from`, `microsoft_provider.py:730-736`). |
| `to` | `list[str]` | Split from the recipient header (`_split_addresses`, `gmail_provider.py:695-700`). |
| `date` | `str \| None` | Header date (Gmail) / `receivedDateTime` (Graph). |
| `body` | `str` | **Plain text with line structure INTACT** (`base.py:78-86`). Newlines and tabs are load-bearing: `_strip_quoted` walks `splitlines()`, the O&M brief parser splits rows on `\n` and columns on `\t`/space-runs. A provider MUST NOT `re.sub(r"\s+", " ")` the plain body — that collapse silently disabled both parsers (W11; CLAUDE.md "A message body is line-structured data"). Only the HTML-fallback path normalises whitespace (`gmail_provider.py:605-607`, `microsoft_provider.py:748-753`). Pinned by `tests/unit/test_mail_body_fidelity.py` (asserts the property the consumers depend on, not just non-emptiness). |
| `html_body` | `str` | **Raw HTML markup** when the message has an HTML part; `""` otherwise (`base.py:88-92`). The O&M brief / Format B parsers try an HTML *table* parse first; a provider that always returns `""` does not fail — it silently takes the weaker text path (`gmail_provider.py:641-649`, `microsoft_provider.py:756-762`). |
| `thread_id` | `str` | **The portable conversation id** — Gmail `threadId`, Graph `conversationId` (`base.py:94-97`). First-class field because reading it out of `raw` is Gmail-only by construction: on Graph, `raw` is `additional_data`, which never carries a conversation id, so `raw["threadId"]` was `None` on every Outlook run (`microsoft_provider.py:812-817`). Pinned by `test_no_caller_reads_the_thread_id_out_of_raw` and `test_both_providers_populate_thread_id` (`tests/unit/test_mail_thread_recovery.py`). |
| `has_attachments` | `bool` | From payload parts (Gmail) / `hasAttachments` (Graph). |
| `raw` | `dict` | Provider-specific residue: Gmail's list stub or full payload; Graph's `additional_data`. **Not portable — do not read structured fields out of it.** |

`hydrate=False` on `fetch_messages` returns identity only (`message_id` +
`thread_id` on Gmail's list stub), skipping the one-extra-round-trip-per-message
hydration Gmail's id-only list endpoint otherwise forces (`base.py:153-163`,
`gmail_provider.py:220-232`). Graph's list is already complete and ignores the
flag (`microsoft_provider.py:389-392`). Pinned by
`test_unhydrated_fetch_makes_no_per_message_request` /
`test_hydrated_fetch_is_still_the_default`.

`get_message(id, include_body=True)` populates BOTH `body` and `html_body`
(`base.py:277-293`); `get_full_message` remains Gmail-only raw payload (see
§5).

---

## 3. Query compilation

### 3.1 Structured parameters (portable) vs query string (partly portable)

`fetch_messages` signature: `base.py:137-151`. Each provider compiles the
structured concepts into its own dialect:

| Concept | Parameter | Gmail compiles to (`gmail_provider.py:200-211`) | Graph compiles to (`microsoft_provider.py:100-140`) |
|---|---|---|---|
| Label work-queue | `labels` / `exclude_labels` | `label:X -label:Y` (spaces hyphenated — `_compile_query`, `gmail_provider.py:166-178`) | `$filter`: `categories/any(c:c eq 'X') and not(categories/any(c:c eq 'Y'))` (`_category_filter`, `microsoft_provider.py:39-56`) |
| Recency | `newer_than_days` | `newer_than:Nd` | `receivedDateTime ge <now-Nd>` |
| Attachments | `has_attachments` | `has:attachment` / `-has:attachment` | `hasAttachments eq true/false` |
| Sender exclusion | `exclude_from` | `-from:domain` | `not(contains(from/emailAddress/address,'domain'))` as pre-filter, **plus mandatory client-side enforcement** (§5) |
| Date window | `after` / `before` | `after:`/`before:` (Gmail `YYYY/MM/DD` accepted) | `receivedDateTime ge/le <bare unquoted UTC ISO literal>` — quoting fails; offsets are CONVERTED to UTC, not truncated (`_odata_datetime`, `microsoft_provider.py:59-97`; `test_offsets_are_converted_to_utc_not_truncated`) |
| Collection | `folder_scope` | `""` / `in:inbox` / `in:sent` / `in:anywhere` (`_GMAIL_SCOPES`, `gmail_provider.py:563-568`) | `/messages` or `/mailFolders/{inbox,sentitems}/messages` — a different **collection**, not a filter (`_GRAPH_SCOPES`, `microsoft_provider.py:233-238`; `microsoft_provider.py:394-402`) |

`folder_scope` accepts exactly `default | inbox | sent | anywhere`; an unknown
value **raises on both backends** rather than silently widening
(`gmail_provider.py:571-578`, `microsoft_provider.py:241-248`;
`test_an_unknown_scope_raises_on_both_backends`). The default is `"default"`,
NOT `"inbox"` — under the old name neither backend actually scoped to the
inbox, so the signature lied about where the search ran (`base.py:222-224`,
`test_the_default_scope_is_not_named_inbox`).

The free-text `query` is provider-native and only PARTLY portable — verified
live 2026-08-11 (`base.py:166-181`):

| Operator | Gmail | Graph |
|---|---|---|
| `from:addr` | yes | yes (KQL) |
| `subject:text` | yes | yes (KQL) |
| plain text | yes | yes |
| `label:x` / `-label:x` | yes | **no** — categories, not labels |
| `is:unread` | yes | **no** — `isRead` via `$filter` |

### 3.2 What cannot be expressed RAISES

Graph forbids combining `$filter` and `$search` on the message collection
(`base.py:227-233`). When any structured parameter produced a `$filter`, the
`query` may only carry the portable `subject:`/`from:` operators, which are
compiled INTO the same `$filter` (`_graph_query_filter`,
`microsoft_provider.py:156-224`, wired at `microsoft_provider.py:420-429`).
Compilation rules, each the fix for a measured defect:

- Operators are found **anywhere** in the string — an anchored per-token
  `re.match` dropped the `from:` following a `subject:`, so the PPA search
  lost its per-LLC sender constraint and `messages[0]` could be another
  entity's invoice (`microsoft_provider.py:170-176`).
- Same-operator terms are **OR'd**, different operators **AND'd** — Gmail's
  own semantics; the naive AND-join of two `from:` clauses is a predicate no
  message can satisfy (`microsoft_provider.py:177-183`).
- Parens and `OR`/`AND` are grammar, not content (`_QUERY_NOISE_RE`,
  `microsoft_provider.py:153`).
- **A free-text remainder RAISES** (`microsoft_provider.py:207-217`). Dropping
  it widens the search to the whole mailbox, and a widened search does not
  look like a failure — it looks like a result (live W11.5 find).

All pinned by `tests/unit/test_mail_query_translation.py`
(`test_free_text_alongside_structured_params_raises`,
`test_multiple_senders_are_ored_not_anded`, etc.).

When NO structured parameter is present, Graph uses `$search` — and the whole
KQL expression must be **double-quoted** (`$search="subject:foo"`); unquoted
returns `400 Syntax error` even for the documented portable operators
(`_graph_search`, `microsoft_provider.py:289-312`).

### 3.3 Label work-queues (the AP intake pattern)

"Tagged X, not yet tagged X/Completed" is structural, not a query string
(`base.py:191-198`; CLAUDE.md "AP Intake"). `step1_fetch.py` passes
`labels=[src]` / `exclude_labels=[src + "/Completed"]` and each provider
compiles its own dialect — verified live on both backends 2026-08-11. A raw
`label:` string here would make the flow Gmail-only again. Graph uses
`$filter` and **never `$search`** for a queue: `$search` is relevance-ranked,
and a queue that drops a poorly-ranked message starves exactly the way AP
intake once starved on unpaginated Gmail reads (`microsoft_provider.py:48-51`).
Graph `/messages/delta` cannot express this queue either — measured, not
assumed: mailbox-wide delta is rejected outright, and folder-scoped delta
accepts neither `$filter` nor `$orderby`, while the AP queue is
category-scoped and spans folders (CLAUDE.md "Graph delta cannot express that
queue"). Pinned by `test_ap_intake_asks_for_the_queue_structurally`,
`test_both_providers_compile_the_same_queue`,
`test_no_module_builds_a_raw_label_query`
(`tests/unit/test_ap_fetch_backlog.py`, `test_mail_query_translation.py`).

---

## 4. Sending rules

| Rule | Where enforced | Pinned by |
|---|---|---|
| **Vendor emails are DRAFTS, never sends.** Only the admin address goes through `send_message` (CLAUDE.md hard rule; `base.py:353-358`). | All dispatch paths call `create_draft()`. | `tests/unit/test_mail_provider_draft_never_sends.py` |
| **`internal_subject()` is applied inside `send_message` ONLY, never `create_draft`.** The transport is the dividing line: send → internal → prefixed; draft → vendor → untouched (`core/email_subject.py:9-20`). Prefix from `company-profile.json -> internal_subject_prefix`, default `"SIPP - "` (`email_subject.py:28`); missing config keeps the default, only explicit `""` disables (`email_subject.py:31-46`). Idempotent (`email_subject.py:49-62`). | Gmail: `gmail_provider.py:353-357` (send) vs `gmail_provider.py:416-417` (draft). Graph: `microsoft_provider.py:525-529` vs `microsoft_provider.py:593`. The shared MIME/model builders deliberately do NOT contain the prefix call (`gmail_provider.py:298-308`, `microsoft_provider.py:463-477`) — keeping it out of the builder is what makes the rule structural. | `tests/unit/test_internal_subject_prefix.py` (`test_gmail_send_message_prefixes`, `test_*_create_draft_never_calls_internal_subject`) |
| **Vendor dispatch subjects are built by `vendor_dispatch_subject()`** (`modules/om-manager/scripts/3-dispatch.py:381`) and carry no internal prefix. A hardcoded `"SIPP \| "` once lived INSIDE the subject f-string and passed the call-site test on both sides of the defect — assert on the **rendered string**, not on how the code was written (CLAUDE.md). | `3-dispatch.py:381` | `test_vendor_subject_carries_no_internal_prefix`, `test_no_source_file_hardcodes_the_legacy_pipe_prefix` |
| **`html_body=` is not optional decoration.** Any sender that builds HTML must pass it at EVERY call site — three senders once built full HTML reports and mailed only the plain text, degraded on every monthly run (CLAUDE.md). Gmail nests plain+html in `multipart/alternative` (`gmail_provider.py:328-334`); Graph sets `BodyType.Html` — Pascal-case; `TEXT`/`HTML` members do not exist and raise (`microsoft_provider.py:488-491`). Drafts honour it identically (`base.py:355-358`). | Both providers, send + draft. | `tests/unit/test_mail_html_body.py` (transport tests + AST walk of every HTML sender, per function) |
| **Graph sends set `save_to_sent_items = True`.** Graph's app-only default DISCARDS the sent copy, making "what did this platform send?" answerable on Gmail and not on Outlook — an audit-trail divergence. Consequence: a message sent to one's own mailbox exists TWICE under one `conversationId`, so cleanup must delete every thread member (CLAUDE.md; `microsoft_provider.py:538-545`). | `microsoft_provider.py:545` | `tests/live/test_graph_mail_live.py` |
| `from_addr` is optional; omitted means the authenticated mailbox. Both backends reject a From that is neither the authenticated user nor an alias (`base.py:258-265`). | Both providers. | `test_gmail_from_addr_is_absent_by_default`, `test_graph_from_addr_is_set_when_given` |
| Graph `send_mail.post` returns `None` — there is no message id to return (`microsoft_provider.py:546-548`). | — | — |

---

## 5. Known asymmetries

| Asymmetry | Gmail | Office365 / Graph | Anchor |
|---|---|---|---|
| `get_full_message()` | Returns raw `payload.parts` / `payload.headers` (`gmail_provider.py:370-380`) | **Gmail-only.** Loud `NotImplementedError` naming the provider — Graph has a flat body + separate attachments collection, no parts tree. The last Gmail-only dependency in an agent path. | `base.py:296-319`; `test_no_module_calls_get_full_message` sweeps callers |
| Principal addressing | Mailbox follows the credential (`me` / delegated subject) | `/me` **does not exist** app-only (`400 delegated authentication flow`); must address `/users/{upn}` via `_mailbox()` — the same `/me` defect fixed in storage survived here because the fix was applied to a call site, not the pattern | `microsoft_provider.py:349-370`; `factory.py:216-223` |
| Free-text search | Native `q=` string | `$search`, whole expression double-quoted; cannot combine with `$filter` — portable operators ride inside the `$filter` instead, free text raises | `microsoft_provider.py:289-312`, `156-224` |
| Labels | First-class many-to-many labels | Gmail label ↔ Graph **category** (recorded decision, NOT folders — `base.py:20-29`). Categories are free-form strings: `create_label` just records the name; `list_labels` surfaces categories seen on recent mail | `microsoft_provider.py:635-656` |
| Delta / incremental sync | n/a (pagination used) | `/messages/delta` unusable for the label queue: mailbox-wide rejected, folder-scoped accepts no `$filter`/`$orderby` — measured 2026-08-11 | CLAUDE.md "Graph delta cannot express that queue" |
| `exclude_from` | Server-side `-from:` works | **Enforced client-side on results.** Exchange stores internal originators as X500/EX addresses resolved to SMTP only on read, so the server-side `contains` matches a string holding no domain; `from`, `sender`, and both combined all leak (measured). The `$filter` clause stays as a cheap pre-filter; a page may come back shorter than `max_results` by design | `_drop_excluded_senders`, `microsoft_provider.py:251-286`; `test_graph_exclude_from_is_enforced_client_side` |
| Sent-mail retention | Always retains | Discards by default app-only; provider sets `save_to_sent_items` | `microsoft_provider.py:545` |
| List hydration | List endpoint returns bare ids; `hydrate=True` costs one `messages.get` per message | List response is already complete; `hydrate` ignored | `gmail_provider.py:220-232`, `microsoft_provider.py:389-392` |
| Missing thread | API 404s natively | `conversationId` filter matching nothing returns **200 + empty collection**; provider manufactures `MailThreadNotFound` | `microsoft_provider.py:700-708` |
| Malformed thread id | `400 invalid id value` (ids are hex) — deliberately NOT translated to not-found; a bad id is a programming error, not a stale thread | `400 ErrorInvalidIdMalformed` (validates decoded binary structure) | `gmail_provider.py:521-527`; `test_gmail_does_not_translate_a_malformed_id_into_a_stale_thread` |
| Send returns | Message id | `""` (Graph returns nothing) | `microsoft_provider.py:546-548` |
| Async bridge | n/a | msgraph SDK is fully async; bridged via `_run` from `core/providers/storage/_graph_base.py` (persistent daemon-thread loop — a per-call `asyncio.run()` closed the loop httpx's pool was bound to, killing the SECOND call) | `microsoft_provider.py:12-16, 23` |
| Kiota bodies | n/a | Must be MODEL objects — a dict raises `'dict' object has no attribute 'serialize'`; `BodyType` members are Pascal-case | `microsoft_provider.py:474-477` |

`get_thread` contract (both backends, `base.py:427-452`): raises
`MailThreadNotFound` when the id resolves to nothing — never returns `{}` or
`{"messages": []}`, which read as "the vendor has not replied" and kill the
O&M recovery path forever. The exception text deliberately contains `404` and
`notFound` because the recovery callers pattern-match the string
(`base.py:38-62`; `test_thread_not_found_carries_the_tokens_the_callers_match_on`).

Base-class defaults (`base.py:271-452`): drafts/threads/`get_message` default
to a **loud `NotImplementedError`**; the three label methods are silent no-ops
— deliberate and audited, because "no labels" is a truthful answer for a
label-less backend, while an empty thread is silent corruption
(`base.py:381-394`; `test_every_concrete_noop_default_is_justified`). A
backend claiming label support must override all three together.

---

## 6. Failure modes and their guards

Each line: the historical defect → the test that pins the fix.

| Defect (one line) | Pinning test |
|---|---|
| Factory dropped `purpose` on the Gmail branch; callers hand-rolled the token lookup, two omitted it → default mailbox / ambient ADC creds with no Gmail scope | `test_no_consumer_hand_rolls_the_token_lookup` (selection) |
| Hand-written 5-file consumer list went stale at 15 consumers → list is DERIVED | `test_the_consumer_list_is_not_empty` + `_consumers()` (selection) |
| Two mailbox resolvers: `mail_mailboxes` inert on the Gmail (default!) backend | `test_mailbox_resolution_is_shared_with_gmail_delegation` |
| Gmail sender wrote lowercase header names; case-sensitive read returned `subject=""`/`to=[]` for every platform-sent message | `test_sent_headers_use_canonical_casing`, `test_headers_are_read_case_insensitively` (html_body) |
| `_gmail_body_text` collapsed whitespace → quoted history re-ticketed as fresh reports; daily brief parsed zero rows | `tests/unit/test_mail_body_fidelity.py` |
| `html_body` hardcoded `""` → HTML table parsers silently took the weaker text path | `test_html_body_is_returned_as_raw_markup` (fidelity) |
| Three HTML senders mailed only the plain half | `test_html_senders_pass_it_at_every_call_site` (html_body) |
| Every Graph call used `client.me` → whole Outlook path unusable app-only | `test_no_graph_provider_hardcodes_the_me_endpoint` (provider abstractions) |
| Per-call `asyncio.run()` closed httpx's loop → second Graph call died | `_run` bridge, `tests/unit/test_provider_abstractions.py` |
| Unquoted `$search` → 400 even on the portable operators | `_graph_search` docstring; `tests/live/test_graph_mail_live.py` |
| Free text silently dropped alongside `$filter` → subject-scoped PPA search became "newest message in the mailbox" | `test_free_text_alongside_structured_params_raises` (query_translation) |
| Anchored operator regex dropped `from:` after `subject:` → could file another entity's invoice | `test_sender_is_kept_when_it_follows_a_subject` |
| `from:` clauses AND-joined → predicate no message satisfies | `test_multiple_senders_are_ored_not_anded` |
| Datetime offsets regex-replaced with `Z` → date windows shifted by hours | `test_offsets_are_converted_to_utc_not_truncated` |
| `raw["threadId"]` returned `None` on every Outlook run → thread recovery, dedup, AP metadata all silently failed | `test_no_caller_reads_the_thread_id_out_of_raw`, `test_both_providers_populate_thread_id` (thread_recovery) |
| Graph answered a missing conversation with 200 + `[]` → recovery never fired; `{}` read as "vendor has not replied" | `test_microsoft_get_thread_raises_on_an_empty_result_set`, `test_no_provider_swallows_get_thread_into_an_empty_dict` |
| Invented ids ("nonexistent-thread-id-0000", `"a"*32`) tested a 400 path, not not-found → not-found tests must DERIVE their ids from live ones | live suites; CLAUDE.md "An id you invented is not a test of 'not found'" |
| `exclude_from` `$filter` leaked internal X500 senders → own mail/telemetry could become vendor dispatch tickets | `test_graph_exclude_from_is_enforced_client_side` |
| Graph app-only send discarded the sent copy → audit trail unanswerable on Outlook | `save_to_sent_items` (`microsoft_provider.py:545`), live Graph suite |
| Hardcoded `"SIPP \| "` inside the vendor subject f-string — passed the call-site test on both sides of the defect | `test_vendor_subject_carries_no_internal_prefix` (asserts the RENDERED string) |
| `folder_scope` default named `inbox` while neither backend scoped to it | `test_the_default_scope_is_not_named_inbox` |
| Gmail `messages.list` called once with no `nextPageToken` → oldest AP mail starved forever; errored messages skipped un-labelled forever | `tests/unit/test_ap_fetch_backlog.py` |
| Mocked fakes written to match the code proved only that the code matched itself (four Graph storage defects, header casing, `$search` quoting) | live suites `tests/live/test_gmail_live.py` (22) / `test_graph_mail_live.py` (24); fakes now mirror introspected SDK surfaces |

**Meta-rule from this table:** mocks cannot validate this layer (CLAUDE.md
"Microsoft Graph — Mocks Cannot Validate This Layer"). Gmail was the default
backend with zero live coverage and shipped a defect that blanked every sent
message's subject. After any change to either provider or
`core/providers/storage/_graph_base.py`, run the live suites — they run
automatically whenever their prerequisites are present
(`tests/capabilities.py`); no opt-in env vars.

---

## 7. Where to change what

### Adding a purpose (a new mail flow)

1. Call `get_mail_provider(purpose="<new>")` — never a provider name, never a
   hand-rolled token path (`factory.py:167-227`).
2. Gmail OAuth tenants: mint `credentials/token-<new>.json`
   (`setup/refresh-gmail-token.py --purpose <new>`). Delegation tenants: no
   token file; optionally map the mailbox in
   `config/local/tenant.json -> mail_mailboxes["<new>"]`.
3. office365 tenants: set `mail_mailboxes["<new>"]` (or rely on
   `mail_mailbox`) — construction raises without a resolved mailbox
   (`factory.py:218-223`).
4. If the flow borrows another purpose's Gmail token, declare it:
   `token_fallbacks=("om",)` — do not fork the resolution.
5. The consumer guards in `tests/unit/test_mail_provider_selection.py` discover
   the new file automatically (derived list); make sure it declares its
   purpose (`test_every_consumer_declares_its_purpose`).

### Adding a provider (a third backend)

1. Subclass `MailProvider` (`base.py:129`); set `name`.
2. Override the abstract core (`fetch_messages`, `fetch_attachments`,
   `send_message`, `close`) plus whatever parity methods the flows need.
   Honour every structured `fetch_messages` parameter in the backend's own
   dialect; anything inexpressible must RAISE, never be dropped (§3.2).
3. `get_thread` must raise `MailThreadNotFound` for a stale/empty id — a
   transport-error-only raise is half the fix (`base.py:440-445`).
4. Label support is all-three-or-none (`list_labels` / `create_label` /
   `modify_message_labels`, `base.py:390-394`).
5. Apply `internal_subject()` in `send_message` only; keep it out of any
   shared message builder (§4).
6. Preserve `body` line structure and surface raw `html_body` (§2).
7. Register in `factory._ALIASES` + the branch in `get_mail_provider`; decide
   how `purpose` reaches the mailbox and document it there.
8. Write the fakes from the REAL SDK surface (introspected, recorded in
   comments — `tests/unit/test_provider_abstractions.py` pattern) and add a
   live suite gated by `tests/capabilities.py` prerequisites, not an opt-in
   env var.

### Adding a query parameter to `fetch_messages`

1. Extend the signature in `base.py` with the portability semantics in the
   docstring (follow `newer_than_days` as the template — `base.py:200-205`).
2. Gmail: append the operator term in `fetch_messages`
   (`gmail_provider.py:200-211`).
3. Graph: add the OData clause in `_graph_mail_filter`
   (`microsoft_provider.py:100-140`). If Graph cannot express it server-side,
   enforce it on the results like `_drop_excluded_senders` — or raise. Never
   drop it.
4. Pin both compilations in `tests/unit/test_mail_query_translation.py` and
   the queue semantics in `test_ap_fetch_backlog.py::test_both_providers_compile_the_same_queue`
   if it affects the label queue.
5. Verify LIVE on both backends — every "portable subset" claim in this layer
   that predated a live run turned out wrong (`base.py:178-181`).

### Changing subject rules

`core/email_subject.py` is the only place. The prefix is config
(`company-profile.json -> internal_subject_prefix`); the application point is
the transport (`send_message` in each provider). Vendor subjects come from
`vendor_dispatch_subject()` (`modules/om-manager/scripts/3-dispatch.py:381`).
Assert on rendered strings.
