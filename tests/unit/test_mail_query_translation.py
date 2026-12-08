"""The Gmail-query -> Graph-$filter compiler, pinned on the queries callers send.

W11.4 translated the six Gmail-only search concepts into structured
``fetch_messages`` parameters so the O&M and PPA scripts run on both backends.
The Graph half of that translation shipped with four defects that all failed
the same way — SILENTLY, by returning the wrong row set rather than an error:

  1. Operators were matched with an ANCHORED ``re.match`` over ``OR``-split
     tokens, so only an operator that LED a token was seen.
     ``subject:"…" from:"billing@vendor"`` compiled to the subject alone: the
     per-LLC sender constraint — the only thing keeping one LLC's invoice from
     matching another's subject prefix — vanished, and the script filed
     whichever invoice was newest against that LLC.
  2. A token beginning with a grouping ``(`` matched nothing, so
     ``(subject:"A" OR subject:"B")`` dropped ``A`` — and a query whose ONLY
     subject was parenthesised lost its subject filter entirely, widening to
     the whole mailbox.
  3. Every ``from:`` became its own top-level clause and the caller joined with
     ``and``, so two senders produced a predicate no message can satisfy.
  4. Free text was dropped rather than refused, which is the same
     whole-mailbox widening in a different disguise.

Every case below is a real query built by a script in this repo.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from core.providers.mail.gmail_provider import _gmail_scope_term
from core.providers.mail.microsoft_provider import (
    _graph_mail_filter,
    _graph_query_filter,
    _graph_scope_folder,
    _odata_datetime,
)

ROOT = Path(__file__).resolve().parents[2]

# The exact shapes the scripts build (see 3-download-and-send-invoices.py and
# 1-download-uptime-report.py::build_search_inputs).
PPA_INVOICE_Q = 'subject:"March 2026 PPA Invoice" from:"billing@vendor.example"'
UPTIME_Q = (
    '(subject:"Contoso - Site Uptime Report" OR subject:"Site Uptime Report" '
    'OR subject:"Uptime Report") '
    '(from:reports@alsoenergy.example OR from:noreply@alsoenergy.example)'
)


def _joined(query: str) -> str:
    return " and ".join(_graph_query_filter(query))


# ── 1. the sender must survive a subject that precedes it ───────────────────


def test_sender_is_kept_when_it_follows_a_subject():
    """The wrong-LLC-invoice bug. An anchored match saw only ``subject:``."""
    out = _joined(PPA_INVOICE_Q)
    assert "contains(subject,'March 2026 PPA Invoice')" in out
    assert "contains(from/emailAddress/address,'billing@vendor.example')" in out, (
        "the per-LLC sender constraint was dropped — the search widens to any "
        f"sender and files the newest match: {out!r}")


def test_subject_is_kept_when_it_follows_a_sender():
    out = _joined('from:ops@example.com subject:"Ground fault"')
    assert "contains(subject,'Ground fault')" in out
    assert "contains(from/emailAddress/address,'ops@example.com')" in out


# ── 2. grouping parens are structure, not content ───────────────────────────


def test_every_or_term_in_a_parenthesised_group_survives():
    """The first term carried the opening ``(`` and was silently dropped."""
    out = _joined(UPTIME_Q)
    for kw in ("Contoso - Site Uptime Report", "Site Uptime Report",
               "Uptime Report"):
        assert f"contains(subject,'{kw}')" in out, f"{kw!r} lost from {out!r}"


def test_a_lone_parenthesised_subject_is_not_dropped():
    """The dangerous shape: dropping this widens to the entire mailbox."""
    assert _graph_query_filter('(subject:"Site Uptime Report")') == [
        "(contains(subject,'Site Uptime Report'))"
    ]


# ── 3. same operator ORs, different operators AND ───────────────────────────


def test_multiple_senders_are_ored_not_anded():
    """AND across two senders is a predicate no message can satisfy — a
    structural guaranteed-zero, not a narrow search."""
    clauses = _graph_query_filter(UPTIME_Q)
    sender_clause = next(c for c in clauses if "emailAddress" in c)
    assert " or " in sender_clause, (
        f"two senders were AND-ed and can never both match: {sender_clause!r}")
    assert " and " not in sender_clause


def test_subject_and_sender_groups_are_anded_together():
    clauses = _graph_query_filter(UPTIME_Q)
    assert len(clauses) == 2, clauses
    assert all(c.startswith("(") and c.endswith(")") for c in clauses), clauses


# ── 4. free text is refused, never dropped ──────────────────────────────────


def test_free_text_alongside_structured_params_raises():
    """$filter and $search cannot combine. Dropping the text widens the search
    to the whole mailbox — the live W11.5 defect."""
    with pytest.raises(ValueError, match="whole mailbox"):
        _graph_query_filter("wasp nest at Harborview")


def test_free_text_mixed_with_operators_also_raises():
    with pytest.raises(ValueError):
        _graph_query_filter('subject:"Invoice" urgent')


def test_structural_noise_is_not_free_text():
    """Parens and OR/AND keywords are grammar; they must not trip the guard."""
    assert _graph_query_filter(UPTIME_Q)
    assert _graph_query_filter('subject:"A" AND from:b@c.d')


def test_an_empty_query_compiles_to_nothing():
    assert _graph_query_filter("") == []
    assert _graph_query_filter("   ") == []


# ── datetime literals ───────────────────────────────────────────────────────


def test_offsets_are_converted_to_utc_not_truncated():
    """The regex version replaced the offset with 'Z', shifting the window by
    the offset's own size while claiming to normalise it."""
    assert _odata_datetime("2026-08-11T00:00:00-07:00") == "2026-08-11T07:00:00Z"
    assert _odata_datetime("2026-08-11T12:00:00+02:00") == "2026-08-11T10:00:00Z"


def test_gmail_date_dialect_and_bare_dates_are_accepted():
    assert _odata_datetime("2026/08/29") == "2026-08-29T00:00:00Z"
    assert _odata_datetime("2026-08-29") == "2026-08-29T00:00:00Z"
    assert _odata_datetime("2026-08-29T06:30:00Z") == "2026-08-29T06:30:00Z"


def test_an_unparseable_date_raises_rather_than_emitting_a_bad_literal():
    with pytest.raises(ValueError):
        _odata_datetime("last tuesday")


def test_date_literals_are_unquoted_in_the_filter():
    """Quoting them is Edm.String and Graph rejects the comparison (live find)."""
    f = _graph_mail_filter(after="2026-08-29", before="2026-09-06")
    assert "receivedDateTime ge 2026-08-29T00:00:00Z" in f
    assert "'2026-08-29" not in f


# ── folder scopes ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("scope,gmail_term,graph_folder", [
    ("default", "", None),
    ("inbox", "in:inbox", "inbox"),
    ("sent", "in:sent", "sentitems"),
    ("anywhere", "in:anywhere", None),
])
def test_every_scope_maps_on_both_backends(scope, gmail_term, graph_folder):
    assert _gmail_scope_term(scope) == gmail_term
    assert _graph_scope_folder(scope) == graph_folder


def test_an_unknown_scope_raises_on_both_backends():
    """Falling through to the whole mailbox is what the parameter exists to
    prevent; a typo must not be quietly wider than the caller asked for."""
    for fn in (_gmail_scope_term, _graph_scope_folder):
        with pytest.raises(ValueError, match="folder_scope"):
            fn("Sent")          # wrong case
        with pytest.raises(ValueError, match="folder_scope"):
            fn("in:sent")       # the Gmail operator, not the scope name


def test_the_default_scope_is_not_named_inbox():
    """It scoped nothing on either backend, so the signature said something
    untrue about where the search ran."""
    import inspect

    from core.providers.mail.base import MailProvider
    from core.providers.mail.gmail_provider import GmailProvider
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    for cls in (MailProvider, GmailProvider, MicrosoftProvider):
        sig = inspect.signature(cls.fetch_messages)
        assert sig.parameters["folder_scope"].default == "default", cls.__name__


# ── no caller may reach for a Gmail-only operator again ─────────────────────


#: Each pattern is the OPERATOR form — colon immediately followed by a value.
#: ``"Created label: %s"`` and a JS object's ``label: expr`` are prose and code,
#: not queries, and a guard that cannot tell them apart gets suppressed.
_GMAIL_ONLY_OPERATORS = (
    r"\bnewer_than:\S",
    r"\bhas:attachment\b",
    r"\bin:(?:sent|anywhere|inbox)\b",
    r"(?:^|[\s(])-from:\S",
    r"(?:^|[\s(])after:\S",
    r"(?:^|[\s(])before:\S",
)

_RAW_LABEL_QUERY = r"(?:^|[\s(])-?label:(?=\S)"


def _query_string_literals(path: Path):
    """Every string a file can hand to a provider, with its line number.

    An AST walk rather than a text scan on purpose. A text scan flags the
    comments that EXPLAIN the migration ("`in:sent` was Gmail-only") as
    violations, and a guard that fires on its own rationale gets suppressed
    rather than fixed. Docstrings are skipped for the same reason.

    **f-strings are reconstructed, with each interpolation rendered as ``{}``.**
    Every query in this repo is an f-string — ``f'label:{ae_label} …'``,
    ``f"after:{after_dt}"`` — and the AST stores those as JoinedStr nodes whose
    Constant fragments are just ``"label:"`` and ``"after:"``. A scanner that
    only looked at plain Constants therefore saw no operator at all and passed
    over the two live defects this guard exists to catch.
    """
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), str(path))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef,
                             ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0].value))

    in_fstring = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            rendered = ""
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    rendered += part.value
                    in_fstring.add(id(part))
                else:
                    rendered += "{}"
            yield rendered, node.lineno

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings and id(node) not in in_fstring:
            yield node.value, node.lineno


def test_no_module_builds_a_gmail_only_search_operator():
    """W11.4 ratchet, derived: the operators must live in the provider that
    compiles them, never in an agent's query string.

    A caller that hardcodes ``in:sent`` returns zero rows in silence on
    Outlook — which is how the thread-recovery search was Gmail-only for as
    long as it was. This guard is what caught the two the W11 sweep missed:
    ``1-parse-alsoEnergy.py::main`` still built ``label:X from:Y after:Z`` for
    the AE alert scan and ``subject:X has:attachment after:Z`` for the CF-CSV
    scan, so BOTH email pathways of the daily O&M agent were Gmail-only after
    a workstream whose entire purpose was removing that.
    """
    offenders: list[str] = []
    for path in sorted((ROOT / "modules").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        for literal, line in _query_string_literals(path):
            for op in _GMAIL_ONLY_OPERATORS:
                if re.search(op, literal):
                    offenders.append(f"{rel}:{line} -> {op!r} in {literal!r}")
    assert not offenders, (
        f"{len(offenders)} Gmail-only search operator(s) in a query string:\n  "
        + "\n  ".join(offenders)
        + "\nUse the structured fetch_messages parameters "
          "(newer_than_days / has_attachments / exclude_from / folder_scope / "
          "after / before) so both backends compile their own dialect."
    )


def test_no_module_builds_a_raw_label_query():
    """``label:``/``-label:`` are the other Gmail-only queue spelling.

    CLAUDE.md already names this rule for AP intake; the O&M alert scan was
    breaking it in ``1-parse-alsoEnergy.py`` the whole time. Pass
    ``labels=``/``exclude_labels=`` and let each provider compile its dialect.
    """
    offenders: list[str] = []
    for path in sorted((ROOT / "modules").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        for literal, line in _query_string_literals(path):
            if re.search(_RAW_LABEL_QUERY, literal):
                offenders.append(f"{rel}:{line} -> {literal!r}")
    assert not offenders, (
        "raw Gmail `label:` queries (use labels=/exclude_labels=):\n  "
        + "\n  ".join(offenders)
    )


# ── exclude_from is enforced on results, not just in the filter ─────────────


def test_graph_exclude_from_is_enforced_client_side():
    """Measured live 2026-08-12: an internally-originated message survives
    ``not(contains(from/emailAddress/address,'<our domain>'))`` on Graph even
    though reading it back reports exactly that address — Exchange stores the
    originator of internal mail as an X500/EX address and resolves it to SMTP
    only on read, so the server-side ``contains`` matches nothing. ``sender``
    behaves the same way, and both combined still leak.

    ``6-vendor-reports.py`` relies on this exclusion to keep our own outbound
    mail and AlsoEnergy's telemetry out of the vendor-report classifier; a leak
    there opens tickets that dispatch real vendors.
    """
    from core.providers.mail.base import MailMessage
    from core.providers.mail.microsoft_provider import _drop_excluded_senders

    msgs = [
        MailMessage(message_id="ours", from_="ops@tenant.example"),
        MailMessage(message_id="ae", from_="powertrack@alsoenergy.com"),
        MailMessage(message_id="vendor", from_="service@summit.example"),
    ]
    kept = _drop_excluded_senders(msgs, ["tenant.example", "alsoenergy.com"])
    assert [m.message_id for m in kept] == ["vendor"]


def test_graph_exclude_from_is_case_insensitive_and_tolerates_blanks():
    from core.providers.mail.base import MailMessage
    from core.providers.mail.microsoft_provider import _drop_excluded_senders

    msgs = [MailMessage(message_id="a", from_="Ops@Tenant.Example")]
    assert _drop_excluded_senders(msgs, ["tenant.example"]) == []
    assert _drop_excluded_senders(msgs, ["", "  ", None]) == msgs
    assert _drop_excluded_senders(msgs, None) == msgs


def test_graph_exclude_from_keeps_a_message_with_no_sender():
    """An empty from_ cannot be judged; keeping it is the safe direction —
    dropping it would silently lose mail the caller never asked to exclude."""
    from core.providers.mail.base import MailMessage
    from core.providers.mail.microsoft_provider import _drop_excluded_senders

    msgs = [MailMessage(message_id="a", from_="")]
    assert _drop_excluded_senders(msgs, ["tenant.example"]) == msgs
