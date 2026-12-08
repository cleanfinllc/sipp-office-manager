"""O&M thread recovery must work on BOTH backends, end to end.

W11.1 made ``get_thread`` raise instead of returning ``{}``, because the O&M
recovery paths key on a not-found EXCEPTION to rediscover a stale draft id. The
raise was the right call and it was only the first link in the chain; the other
two were still Gmail-only, so on Outlook the chain went:

    get_thread(stale id)  ->  200 + empty list, NO exception
                              (Graph answers a conversationId filter that
                               matches nothing with a perfectly good success)
    _recover_thread_id()  ->  reads raw["threadId"]; `raw` on Graph is
                              additional_data and never carries one -> None

Either link alone is enough to make recovery impossible, and neither announces
itself: the first reads as "the vendor has not replied", the second as "no sent
thread found". This file pins all three links.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from core.providers.mail.base import MailMessage, MailProvider, MailThreadNotFound

ROOT = Path(__file__).resolve().parents[2]

# The two O&M scripts that recover a stale thread id.
_RECOVERY_FILES = [
    "modules/om-manager/scripts/3-dispatch.py",
    "modules/om-manager/scripts/4-monitor-threads.py",
]

# The predicate and the recovery search itself live here — ONE definition the
# two scripts above import. Checks about the recovery *logic* scan this file;
# checks about the two scripts scan them for calling into it.
_RECOVERY_MODULE = "core/gmail_thread_ids.py"


# ── link 1: the not-found signal exists on every backend ────────────────────


def test_thread_not_found_carries_the_tokens_the_callers_match_on():
    """``3-dispatch``/``4-monitor`` do ``"404" in str(e) or "notFound" in str(e)``.

    A not-found exception that does not carry those tokens falls through to the
    generic error branch and the thread is never recovered — so the token text
    is part of the contract, not cosmetic.
    """
    err = str(MailThreadNotFound("AAQk-stale", provider="office365"))
    assert "404" in err
    assert "notFound" in err
    assert "AAQk-stale" in err


def test_recovery_branches_still_key_on_those_tokens():
    """If a caller stops matching those tokens, the exception above is useless.
    Derived from the source so the two halves cannot drift apart.

    Scanned in ``core/gmail_thread_ids.py``, which is where the predicate the
    two scripts call now lives — it was duplicated verbatim into both of them
    until 2026-08-17."""
    src = (ROOT / _RECOVERY_MODULE).read_text(encoding="utf-8")
    assert re.search(r'"404" in \w+', src), _RECOVERY_MODULE
    assert '"notFound"' in src, _RECOVERY_MODULE


def test_base_get_thread_raises_naming_the_provider():
    class _Bare(MailProvider):
        name = "bare-test"

        def fetch_messages(self, *a, **k):
            raise NotImplementedError

        def fetch_attachments(self, *a, **k):
            return []

        def send_message(self, *a, **k):
            return ""

        def close(self):
            return None

    with pytest.raises(NotImplementedError, match="_Bare"):
        _Bare().get_thread("any")


def test_microsoft_get_thread_raises_on_an_empty_result_set():
    """The heart of it: on Graph a stale conversation id is a SUCCESSFUL empty
    response, not an error. Returning ``{"messages": []}`` there satisfies
    W11.1's "never return {}" in form while reproducing it exactly in
    substance — the caller reads "no replies" and recovery never fires.

    Asserted on the AST rather than by driving the SDK: the empty-result branch
    must raise, and it must raise BEFORE the return that builds the dict.
    """
    src = (ROOT / "core/providers/mail/microsoft_provider.py").read_text(
        encoding="utf-8")
    cls = next(n for n in ast.parse(src).body
               if isinstance(n, ast.ClassDef) and n.name == "MicrosoftProvider")
    fn = next(n for n in cls.body
              if isinstance(n, ast.FunctionDef) and n.name == "get_thread")

    raises = [n for n in ast.walk(fn) if isinstance(n, ast.Raise)]
    assert raises, (
        "MicrosoftProvider.get_thread never raises — a stale conversation id "
        "returns 200 + [] on Graph, so without a raise the not-found signal "
        "is lost and O&M thread recovery cannot fire on this backend.")
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
    assert min(r.lineno for r in raises) < min(r.lineno for r in returns), (
        "the empty-result raise must come before the dict return, or an empty "
        "conversation is reported as a real thread with no messages")


class _FakeHttpError(Exception):
    """Shaped like googleapiclient.errors.HttpError: carries resp.status."""

    def __init__(self, status: int, message: str):
        self.resp = type("R", (), {"status": status})()
        super().__init__(message)


def _gmail_with_thread_response(monkeypatch, *, raises=None, returns=None):
    from core.providers.mail.gmail_provider import GmailProvider

    class _Threads:
        def get(self, **kw):
            class _Req:
                def execute(_self):
                    if raises is not None:
                        raise raises
                    return returns
            return _Req()

    class _Users:
        def threads(self):
            return _Threads()

    class _Svc:
        def users(self):
            return _Users()

    p = GmailProvider.__new__(GmailProvider)
    p._service = None
    monkeypatch.setattr(GmailProvider, "_get_service", lambda self: _Svc())
    return p


def test_gmail_translates_a_404_into_the_same_exception_as_graph(monkeypatch):
    """Both backends raise ONE type for a stale id, so a caller can key on the
    type instead of parsing an error string."""
    p = _gmail_with_thread_response(
        monkeypatch, raises=_FakeHttpError(404, "Requested entity was not found"))
    with pytest.raises(MailThreadNotFound):
        p.get_thread("ffffffffffffffff")


def test_gmail_treats_a_thread_with_no_messages_as_not_found(monkeypatch):
    """Symmetry with Graph: an empty thread reads as 'no vendor replies'."""
    p = _gmail_with_thread_response(monkeypatch, returns={"id": "t", "messages": []})
    with pytest.raises(MailThreadNotFound):
        p.get_thread("ffffffffffffffff")


def test_gmail_does_not_translate_a_malformed_id_into_a_stale_thread(monkeypatch):
    """Found by the first live Gmail run (2026-08-12): Gmail answers a
    non-hex id with **400 invalid id value**, not 404. Translating a 400 would
    send recovery hunting by subject for a thread that was never sent, and
    hide a real programming error behind a recoverable-looking signal."""
    p = _gmail_with_thread_response(
        monkeypatch, raises=_FakeHttpError(400, "invalid id value"))
    with pytest.raises(Exception) as exc:
        p.get_thread("nonexistent-thread-id-0000")
    assert not isinstance(exc.value, MailThreadNotFound)


def test_gmail_returns_a_populated_thread_unchanged(monkeypatch):
    thread = {"id": "t", "messages": [{"id": "m1"}]}
    p = _gmail_with_thread_response(monkeypatch, returns=thread)
    assert p.get_thread("ffffffffffffffff") == thread


def test_no_provider_swallows_get_thread_into_an_empty_dict():
    """The original defect shape, swept across every provider."""
    for path in sorted((ROOT / "core/providers/mail").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.FunctionDef) and node.name == "get_thread"):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.ExceptHandler):
                    body = sub.body
                    if (len(body) == 1 and isinstance(body[0], ast.Return)
                            and isinstance(body[0].value, ast.Dict)
                            and not body[0].value.keys):
                        pytest.fail(
                            f"{path.name}:{sub.lineno} get_thread swallows into "
                            "{} — O&M thread recovery would never fire")


# ── link 2: the thread id is a portable field, not a Gmail raw key ──────────


def test_mailmessage_exposes_thread_id():
    assert MailMessage(message_id="m", thread_id="t").thread_id == "t"


@pytest.mark.parametrize("rel", _RECOVERY_FILES + [
    "modules/om-manager/scripts/6-vendor-reports.py",
    "modules/ap-checker/scripts/step1_fetch.py",
])
def test_no_caller_reads_the_thread_id_out_of_raw(rel):
    """``raw["threadId"]`` is Gmail's list stub. On Graph ``raw`` is
    ``additional_data`` and carries no thread id at all, so every one of these
    lookups silently produced None on Outlook: recovery gave up, and
    6-vendor-reports' one-ticket-per-conversation dedup never fired so each
    reply opened its own ticket.

    A bare ``.get("threadId")`` is allowed only as a fallback AFTER the neutral
    field, which is why the check is on the neutral field being present on the
    same line.
    """
    src = (ROOT / rel).read_text(encoding="utf-8")
    offenders = []
    for node in ast.walk(ast.parse(src, rel)):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "threadId"):
            continue
        line = src.splitlines()[node.lineno - 1]
        if ".thread_id" not in line:
            offenders.append(f"{rel}:{node.lineno} -> {line.strip()}")
    assert not offenders, (
        "thread id read from the Gmail-only raw payload without the neutral "
        "MailMessage.thread_id:\n  " + "\n  ".join(offenders))


def test_both_providers_populate_thread_id():
    """Derived: each provider must assign the field, or the callers above get
    an empty string and are back where they started."""
    for rel, source_attr in (
        ("core/providers/mail/gmail_provider.py", "threadId"),
        ("core/providers/mail/microsoft_provider.py", "conversation_id"),
    ):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "thread_id=" in src, f"{rel} never sets MailMessage.thread_id"
        assert source_attr in src, (
            f"{rel} sets thread_id but not from {source_attr} — that is the "
            "backend's own conversation identifier")


# ── link 3: the recovery search itself stays portable ──────────────────────



def test_recovery_searches_sent_then_everywhere_by_scope():
    """``in:sent`` is a Gmail operator and a different COLLECTION on Graph.

    Scanned in the shared recovery module rather than per script — the search
    used to be copy-pasted into both, and the two copies had already drifted."""
    src = (ROOT / _RECOVERY_MODULE).read_text(encoding="utf-8")
    assert 'for scope in ("sent", "anywhere")' in src
    assert "folder_scope=scope" in src


# ── link 4: a stale DRAFT id answers 400, not 404 ────────────────────────────



def _load_recovery_module(rel: str):
    """Import an O&M script under a synthetic name (the real names start with
    a digit, so a normal ``import`` is impossible)."""
    import importlib.util

    path = ROOT / rel
    name = "w13_" + re.sub(r"\W", "_", rel)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("rel", _RECOVERY_FILES)
def test_draft_shaped_400_routes_into_recovery(rel):
    """The 2026-08-17 om_threads incident (findings/20260817T041923Z.jsonl):
    ``gmail_thread_id = r2700000000000000001`` is a real Gmail DRAFT id
    (``r`` + digits, non-hex — a fresh draft's id is its own message id), and
    Gmail answers a non-hex id with ``400 Invalid id value`` — NOT 404 — so
    the branch that matched only ``404``/``notFound`` let the identical
    stale-draft defect fall through to the loud-error branch and the id was
    never recovered.

    A 400 on a DRAFT-shaped id is the same defect class as a 404 (a draft id
    is not a thread id); a 400 on any other id shape stays a genuine,
    unexpected failure. ``r2700000000000000001`` is the literal incident id,
    not an invented fixture.
    """
    mod = _load_recovery_module(rel)
    real_incident = "r2700000000000000001"
    assert mod._is_stale_thread_error("400 Invalid id value", real_incident)
    assert mod._is_stale_thread_error(
        "Invalid id value: 'r2700000000000000001'", real_incident)
    # 404/notFound stays recoverable for any id shape (the pre-existing path).
    assert mod._is_stale_thread_error("404 notFound", "ab12cd34ef56ab78")
    # A 400 on a non-draft-shaped id is a programming error, not a stale draft.
    assert not mod._is_stale_thread_error("400 Invalid id value", "ab12cd34ef56ab78")
    assert not mod._is_stale_thread_error(
        "400 Invalid id value", "nonexistent-thread-id-0000")


@pytest.mark.parametrize("rel", _RECOVERY_FILES)
def test_negative_draft_ids_route_into_recovery_too(rel):
    """A Gmail draft id is ``r`` + a **signed** int64 in decimal, so about half
    of them are negative: ``r-1100000000000000002`` is a real one (it appears
    verbatim in a public Gmail API ``Invalid id value`` report). The first fix
    for the 2026-08-17 incident used ``^r\\d+$``, which matches only the
    positive half — every negative draft id would have reproduced that
    incident exactly, falling through to the loud-error branch and never
    recovering. The pattern is ``^r-?\\d+$``.
    """
    mod = _load_recovery_module(rel)
    negative_draft = "r-1100000000000000002"
    assert mod._is_stale_thread_error("400 Invalid id value", negative_draft)
    assert mod._is_stale_thread_error(
        f"Invalid id value: '{negative_draft}'", negative_draft)
    # Still not a licence for any hyphenated string — the digits are required.
    assert not mod._is_stale_thread_error(
        "400 Invalid id value", "r-not-a-number")


def test_recovery_branches_route_through_the_predicate():
    """The scripts must call the shared predicate, not reimplement the token
    match inline — otherwise the behavioural guard above tests a function
    nothing calls. The old tokens stay inside the predicate (pinned by
    test_recovery_branches_still_key_on_those_tokens)."""
    for rel in _RECOVERY_FILES:
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "_is_stale_thread_error(" in src, rel


def test_the_predicate_has_exactly_one_definition():
    """Both scripts carried verbatim copies of the predicate, the draft-id
    regex AND ``_recover_thread_id`` until 2026-08-17 — and the two
    ``_recover_thread_id`` copies had already drifted in their comments. That
    duplication is what made a one-character pattern bug a two-file fix. The
    definition lives in ``core/gmail_thread_ids.py``; the scripts import it.

    Same rule as ``core/inverter_names.py``, ``core/gcp_jobs.py`` and
    ``CRITICAL_CHECKS``: one definition, the readers import it.
    """
    from core import gmail_thread_ids

    assert gmail_thread_ids.DRAFT_ID_RE.pattern == r"^r-?\d+$"
    for rel in _RECOVERY_FILES:
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "from core.gmail_thread_ids import" in src, (
            f"{rel} does not import the shared recovery module")
        assert "_DRAFT_ID_RE = re.compile" not in src, (
            f"{rel} re-declares the draft-id pattern — a second definition is "
            "how the sign bug would survive in one file after being fixed in "
            "the other")
        # The recovery search body must not be copied back in either.
        assert "SELECT subject FROM dispatch_log" not in src, (
            f"{rel} re-inlines the recovery search instead of calling "
            "core.gmail_thread_ids.recover_thread_id")

