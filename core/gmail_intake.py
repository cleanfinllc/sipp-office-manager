"""Gmail-side AR/AP mail routing: label tree, server-side filters, and the sweep.

`Acme-invoice`-style AP labelling was collecting two incompatible things. It is
meant to be **AP** — bills we owe. It was also collecting **AR** — the PPA
invoices we ISSUE to customers, plus those customers' replies — because the AP
filter matched on the full-text word "invoice" plus an attachment, and every PPA
invoice has both. Any AP figure computed from that label was wrong by the volume
of AR that had leaked in.

Four facts about Gmail shape everything here. Each one has already produced a
bug:

1. **Gmail runs EVERY matching filter.** There is no ordering and no
   stop-processing. Adding an AR filter beside the AP filter does not divert
   anything — it just means PPA invoices get both labels. The AP filter must
   itself be narrowed. This is the single most important fact in this module.
   (Used constructively too: the AP criteria are expressed as TWO filters whose
   union is what we want, because one criteria object cannot say
   "attachment OR subject-match".)
2. **There is no filter-update API.** `users.settings.filters` supports only
   list / get / create / delete, so every edit is delete-then-create and yields
   a new id. Reconcile by comparing CRITERIA, never by storing ids.
3. **Filters never run on outbound mail and never run retroactively.** Roughly a
   third of the PPA corpus is invoices we sent, which no filter will ever touch;
   and a newly created filter labels nothing that already exists. Hence
   `sweep()` — it is not optional, and every filter change needs one.
4. **Sub-labels are independent labels.** `label:X` does NOT return messages
   labelled `label:X/Child`. Every write here applies parent AND child so that
   the parent stays a reliable "all AR" query.

Gmail-only by construction: `users.settings.filters` has no Microsoft Graph
equivalent (categories are not server-side rules). Same reporting contract as
`MailProvider.get_full_message` — an office365 tenant gets a named limitation,
not an AttributeError.
"""
from __future__ import annotations

from typing import Iterable, Iterator

from core.config_loader import get_config

__all__ = [
    "ar_labels", "ar_originator_domains", "ap_labels",
    "q_ar_invoices", "q_ar_responses", "nq_ar_responses",
    "ap_filter_specs", "ar_filter_specs", "ap_relay_senders", "tenant_domain", "sweep_buckets", "audit_queries",
    "filter_matches",
    "quote_label", "criteria_match", "assert_gmail_backend", "chunked",
]

# Gmail caps batchModify at 1000 ids; leave headroom rather than sit on the edge.
BATCH_SIZE = 900


def assert_gmail_backend() -> None:
    """Refuse loudly on a non-Gmail tenant instead of failing at the first call."""
    backend = (get_config("tenant").get("mail_provider") or "gmail").lower()
    if backend != "gmail":
        raise NotImplementedError(
            f"gmail_intake works only on the Gmail backend (tenant mail_provider="
            f"{backend!r}). Server-side filters are a Gmail settings feature; "
            "Microsoft Graph has no equivalent — categories are labels, not rules."
        )


# ── Config accessors ─────────────────────────────────────────────────────────

def _routing() -> dict:
    return get_config("mail-routing")


def ar_labels() -> dict:
    """{'parent','invoices','responses','paid'} -> label names."""
    return dict(_routing().get("ar", {}).get("labels", {}))


def ar_label_colors() -> dict:
    return dict(_routing().get("ar", {}).get("label_colors", {}))


def ar_subject_phrase() -> str:
    return _routing().get("ar", {}).get("subject_phrase", "")


def ar_keeps_inbox() -> bool:
    """AR deliberately stays in the inbox — this is money owed, and the owner
    asked to keep it visible. Differs from every other filter here."""
    return bool(_routing().get("ar", {}).get("keep_in_inbox", True))


def ar_originator_domains() -> list[str]:
    """Domains that ISSUE our PPA invoices.

    The tenant's own domain is DERIVED from tenant.json rather than restated in
    mail-routing.json — invoices originate three ways (the generator direct, an
    operations@ relay, and staff issuing by hand) and the last two are both the
    tenant domain. Keying on the domain means a new colleague who starts
    invoicing does not silently fall through to Responses.
    """
    domains = {d.strip().lower() for d in
               _routing().get("ar", {}).get("originator_domains", []) if d and d.strip()}
    own = tenant_domain()
    if own:
        domains.add(own)
    return sorted(domains)


def ap_labels() -> dict:
    """AP label names come from the ap-checker module config — ONE definition.

    `step1_fetch` drives its work queue off exactly these two names; restating
    them here is how the queue and the filter would drift apart.
    """
    from core.config_loader import module_config_path
    import json
    with open(module_config_path("ap-checker", "ap-config.json")) as fh:
        gmail = json.load(fh).get("gmail", {})
    return {"parent": gmail.get("source_label", ""),
            "completed": gmail.get("completed_label", "")}


def ap_subject_terms() -> list[str]:
    return [t for t in _routing().get("ap", {}).get("subject_terms", []) if t]


def internal_subject_marker() -> str:
    """The prefix the platform stamps on its own mail, so intake can exclude it.

    Derived from company-profile rather than hardcoded: `core/email_subject.py`
    owns the prefix and the AP filter's negation must track it, or the
    platform's own reports get filed as bills (7 were, before this).
    """
    prefix = get_config("company-profile").get("internal_subject_prefix", "SIPP - ")
    return prefix.replace("-", " ").replace("|", " ").strip() or "SIPP"


# ── Query construction ───────────────────────────────────────────────────────

def quote_label(name: str) -> str:
    """`label:"..."` — always quoted.

    Label names here contain `-` and `/`; Gmail's query parser reads a bare
    hyphen as negation, so an unquoted `label:Acme-ppa/Invoices` is a different
    (and silently wrong) query.
    """
    return f'label:"{name}"'


def _originator_clause() -> str:
    return " OR ".join(f"from:{d}" for d in ar_originator_domains())


def q_ar_invoices() -> str:
    """PPA invoices we issued."""
    return f'subject:"{ar_subject_phrase()}" ({_originator_clause()})'


def q_ar_responses() -> str:
    return f'subject:"{ar_subject_phrase()}"'


def nq_ar_responses() -> str:
    return _originator_clause()


def tenant_domain() -> str:
    return (get_config("tenant").get("oauth_allowed_domain") or "").strip().lower()


def ap_relay_senders() -> list[str]:
    """Addresses on OUR domain that carry OUTSIDE mail: Google Groups.

    A vendor billing through a group arrives as
    `'Acme Pest' via Operations <operations@ourdomain>` — From is rewritten to
    the group, so "not from our domain" alone would drop real bills. Derived
    from company-profile `notification_email` (the operations group) plus
    mail-routing `ap.relay_senders`; only addresses on the tenant domain count,
    since nothing else needs exempting.
    """
    dom = tenant_domain()
    if not dom:
        return []
    cands = [get_config("company-profile").get("notification_email") or ""]
    cands += list(_routing().get("ap", {}).get("relay_senders", []) or [])
    out = []
    for a in cands:
        a = str(a).strip().lower()
        if a.endswith("@" + dom) and "change_me" not in a and a not in out:
            out.append(a)
    return out


def _internal_correspondence_clause() -> str:
    """Mail a colleague sent us that is NOT a forwarded bill.

    Arm A matched "invoice" anywhere in the body — quoted history included — so
    every internal thread with a PDF that ever mentioned an invoice was labelled
    AP and archived out of the inbox. Measured 2026-12-11: 108 of 213 review
    rows were own-domain mail that was not a forward (construction docs, legal,
    statements, replies quoting our PPA invoices). A forward stays IN: staff
    inject a vendor bill by forwarding it from their own address (CLAUDE.md,
    AP Intake), and a group relay stays in because vendors bill through it.
    Empty when no tenant domain is configured.
    """
    dom = tenant_domain()
    if not dom:
        return ""
    keep = " ".join(f"-from:{a}" for a in ap_relay_senders())
    return f"(from:{dom} {keep} -subject:fwd -subject:fw)".replace("  ", " ")


def _ap_negation() -> str:
    """What AP must never swallow: our own platform mail, AR, and our own
    correspondence that is not a forwarded bill."""
    neg = f'{internal_subject_marker()} OR subject:"{ar_subject_phrase()}"'
    internal = _internal_correspondence_clause()
    return f"{neg} OR {internal}" if internal else neg


def _ap_subject_clause() -> str:
    terms = " OR ".join(f'"{t}"' if " " in t else t for t in ap_subject_terms())
    return f"subject:({terms})"


def ap_filter_specs() -> list[dict]:
    """The AP criteria, as TWO filters whose union is the intended match.

    One Gmail criteria object cannot express "has an attachment OR the subject
    looks like a bill" — `hasAttachment` is a flag, not a query term. Since
    Gmail runs every matching filter and re-adding a label is a no-op, two
    filters expressing the two arms is the honest encoding.

    Arm A is today's behaviour, narrowed so AR stops matching it. Arm B drops
    the attachment requirement for subject-scoped mail only, which is what makes
    portal-link invoices (ERP / accounting SaaS send a link, never a PDF)
    visible at all.

    Measured before adopting: subject-scoping ALONE would have missed 89 of the
    158 messages then in the AP label — real bills whose subject never says
    "invoice" (`Re: Meridian Health transaction`, `CITY OF FAIRHAVEN PAYMENT
    NOTICE`, `Re: Reminder: SMA Peak3 ... Inv 1 at 411`). The union regresses
    nothing.
    """
    ap = ap_labels()
    return [
        {"name": "AP: attachment arm",
         "criteria": {"query": "invoice", "hasAttachment": True,
                      "negatedQuery": _ap_negation()},
         "add": [ap["parent"]], "remove": ["INBOX"]},
        {"name": "AP: subject arm (no attachment)",
         "criteria": {"query": _ap_subject_clause(),
                      "negatedQuery": _ap_negation()},
         "add": [ap["parent"]], "remove": ["INBOX"]},
    ]


def ar_filter_specs() -> list[dict]:
    """Two buckets x two labels = FOUR filters. One user label per filter.

    Gmail rejects an action carrying more than one user label —
    `400 "Too many user labels in filter"`. The brief specifies
    `addLabelIds: [parent, child]`, which simply cannot be created; it was
    blocked on scope before it ever reached a real create call.

    Both labels are still required, because sub-labels are independent: without
    the parent, `label:<parent>` stops being a reliable "all AR" query, and
    without the child the two buckets are indistinguishable. So each bucket is
    expressed as two filters with IDENTICAL criteria, one per label — Gmail runs
    every matching filter, so both land at delivery and the parent/child
    invariant holds continuously rather than only just after a sweep.

    (The sweep has no such limit: `messages.batchModify` takes both at once.)
    """
    lab = ar_labels()
    remove: list[str] = [] if ar_keeps_inbox() else ["INBOX"]
    buckets = [
        ("AR: PPA invoices issued", {"query": q_ar_invoices()},
         [lab["parent"], lab["invoices"]]),
        ("AR: PPA customer replies",
         {"query": q_ar_responses(), "negatedQuery": nq_ar_responses()},
         [lab["parent"], lab["responses"]]),
    ]
    return [{"name": f"{name} -> {label}", "criteria": criteria,
             "add": [label], "remove": remove}
            for name, criteria, labels in buckets for label in labels]


def sweep_buckets() -> list[tuple[str, list[str]]]:
    """(query, labels to add). Idempotent — re-adding a label is a no-op."""
    lab = ar_labels()
    return [
        (q_ar_invoices(), [lab["parent"], lab["invoices"]]),
        (f"{q_ar_responses()} -({nq_ar_responses()})", [lab["parent"], lab["responses"]]),
    ]


def leak_query() -> str:
    """AR sitting in the AP label. Must be 0 once the AP filter is narrowed."""
    return f'subject:"{ar_subject_phrase()}" {quote_label(ap_labels()["parent"])}'


def internal_noise_query() -> str:
    """Our own platform reports sitting in the AP label.

    They predate the filter's negation, and filters are not retroactive, so
    nothing removes them but a sweep.
    """
    return f'{quote_label(ap_labels()["parent"])} {internal_subject_marker()}'


def audit_queries() -> dict[str, str]:
    lab, ap = ar_labels(), ap_labels()
    return {
        "AR total": quote_label(lab["parent"]),
        "  invoices issued": quote_label(lab["invoices"]),
        "  customer replies": quote_label(lab["responses"]),
        "  marked paid": quote_label(lab["paid"]),
        "AP total": quote_label(ap["parent"]),
        "LEAK: AR still in AP": leak_query(),
        "GAP: AR with no AR label": f'subject:"{ar_subject_phrase()}" -{quote_label(lab["parent"])}',
        "NOISE: platform mail in AP": internal_noise_query(),
    }


# ── Reconciliation helpers ───────────────────────────────────────────────────

_CRITERIA_KEYS = ("query", "negatedQuery", "hasAttachment", "from", "to", "subject",
                  "excludeChats", "size", "sizeComparison")


def filter_matches(existing: dict, spec: dict, label_ids: dict) -> bool:
    """Does an existing Gmail filter already implement this spec?

    Compares criteria AND the labels added. Criteria alone is not enough now
    that a bucket is expressed as several filters sharing one criteria object
    and differing only in which label they add — matching on criteria would
    treat them as the same filter and reconcile would create one and delete the
    other on every run.
    """
    if not criteria_match(existing.get("criteria", {}), spec["criteria"]):
        return False
    want = {label_ids[n] for n in spec["add"] if n in label_ids}
    return set(existing.get("action", {}).get("addLabelIds", [])) == want


def criteria_match(a: dict, b: dict) -> bool:
    """Compare two filter criteria on the fields that define them.

    Reconciliation keys on this and never on filter ids, because there is no
    update API: every edit produces a new id, so a stored id is stale the moment
    it is used.
    """
    return ({k: a.get(k) for k in _CRITERIA_KEYS if k in a}
            == {k: b.get(k) for k in _CRITERIA_KEYS if k in b})


def chunked(seq: list, n: int = BATCH_SIZE) -> Iterator[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def resolve_label_ids(existing: dict, names: Iterable[str]) -> list[str]:
    """Names -> ids, raising on an unknown name.

    Label ids are account-specific and the `Label_39` form is not stable across
    accounts, so they are resolved by NAME at runtime and never written down.
    """
    out = []
    for n in names:
        if n not in existing:
            raise KeyError(f"label {n!r} does not exist — run the labels step first")
        out.append(existing[n])
    return out
