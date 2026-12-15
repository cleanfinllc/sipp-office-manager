"""The message body a provider returns must survive the parsers that read it.

W11 moved the O&M scripts off Gmail's ``payload.parts`` tree and onto
``MailProvider.get_message(include_body=True)``. The move was right; the first
implementation quietly changed the SHAPE of the text it handed back, and both
consumers degraded silently rather than failing:

  * ``_gmail_body_text`` ended every branch with ``re.sub(r"\\s+", " ", ...)``,
    so every message came back as one line.
    ``6-vendor-reports.py::_strip_quoted`` walks ``splitlines()`` to cut the
    quoted history off a reply — with one line it can never match a sentinel,
    so the whole quoted thread reached the classifier and old problem
    descriptions re-ticketed themselves as fresh vendor reports.
    ``1-parse-alsoEnergy.py::_parse_brief_rows`` splits rows on ``\\n`` and
    columns on ``\\t``/two-or-more spaces — collapsing removes both, so the
    daily brief parsed zero rows and logged "skipped".
  * ``decode_body`` returned ``html_text=""`` unconditionally, retiring the
    HTML *table* parse that both the brief and Format B try FIRST because it
    is the more reliable structure.

Neither failure raised. That is what makes them worth a guard: the tests that
existed asserted a body came back non-empty, which stayed true throughout.
These assert on the property the CONSUMERS actually depend on.
"""
from __future__ import annotations

import base64

from core.providers.mail.base import MailMessage
from core.providers.mail.gmail_provider import _gmail_body_text, _gmail_html_body


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode()


REPLY_TEXT = (
    "Thanks!\n"
    "\n"
    "On Mon, Aug 3, 2026 at 9:00 AM Ops <ops@example.com> wrote:\n"
    "> Inverter 3 at Harborview is reporting a ground fault\n"
    "> and has been offline since Saturday.\n"
)

BRIEF_TEXT = (
    "Site Name\tInverter ID\tInverter CF (%)\tLocal Site Avg (%)\tStatus\n"
    "Harborview\tInv 1\t81.2\t79.4\tnormal\n"
    "Harborview\tInv 3\t0.0\t79.4\tnon-working\n"
)

BRIEF_HTML = (
    "<html><body><table>"
    "<tr><td>Harborview</td><td>Inv 1</td><td>81.2</td><td>79.4</td><td>normal</td></tr>"
    "</table></body></html>"
)


def _multipart(plain: str | None = None, html: str | None = None) -> dict:
    parts = []
    if plain is not None:
        parts.append({"mimeType": "text/plain", "body": {"data": _b64(plain)}})
    if html is not None:
        parts.append({"mimeType": "text/html", "body": {"data": _b64(html)}})
    return {"mimeType": "multipart/alternative", "parts": parts}


# ── plain text keeps its lines ──────────────────────────────────────────────


def test_plain_body_preserves_newlines():
    """The whole point: a multipart text/plain body comes back with its lines."""
    out = _gmail_body_text(_multipart(plain=REPLY_TEXT, html="<p>ignored</p>"))
    assert out.splitlines()[0] == "Thanks!"
    assert len(out.splitlines()) > 1, (
        f"body was collapsed to a single line: {out!r}")


def test_plain_body_preserves_tabs():
    """The brief parser splits columns on \\t — collapsing whitespace eats them."""
    out = _gmail_body_text(_multipart(plain=BRIEF_TEXT))
    assert "\t" in out, f"tab column separators were lost: {out!r}"
    assert len(out.splitlines()) == 3, f"row structure lost: {out!r}"


def test_nested_multipart_still_preserves_newlines():
    """multipart/mixed wrapping multipart/alternative is the common real shape."""
    inner = _multipart(plain=REPLY_TEXT, html="<p>x</p>")
    outer = {"mimeType": "multipart/mixed", "parts": [inner]}
    assert len(_gmail_body_text(outer).splitlines()) > 1


def test_single_part_plain_preserves_newlines():
    """The single-part branch and the multipart branch must agree.

    They did not: the first version collapsed only the multipart branch, so the
    same message returned a different shape depending on whether the sender
    happened to attach anything.
    """
    payload = {"mimeType": "text/plain", "body": {"data": _b64(REPLY_TEXT)}}
    assert len(_gmail_body_text(payload).splitlines()) > 1


# ── the consumer that depends on it ─────────────────────────────────────────


def _strip_quoted(text: str) -> str:
    """Verbatim copy of ``6-vendor-reports.py::_strip_quoted``.

    Copied rather than imported because the module name starts with a digit and
    is not importable. If the original changes, this guard should change with
    it — the point is the CONTRACT between the provider and a line-based
    consumer, not this specific function.
    """
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if stripped.startswith("From:") and out:
            break
        if stripped.startswith("________"):
            break
        if stripped.startswith("On ") and " wrote:" in stripped:
            break
        out.append(line)
    return " ".join(" ".join(out).split())


def test_quoted_history_is_strippable_from_a_provider_body():
    """The failure this whole file exists for.

    A collapsed body makes ``_strip_quoted`` a no-op, and a "Thanks!" reply
    inherits the original problem description — which is exactly what turns a
    vendor's acknowledgement into a second ticket for a fault already tracked.
    """
    body = _gmail_body_text(_multipart(plain=REPLY_TEXT))
    cleaned = _strip_quoted(body)
    assert cleaned == "Thanks!", f"quoted history survived stripping: {cleaned!r}"
    assert "ground fault" not in cleaned


def test_brief_rows_are_parseable_from_a_provider_body():
    """Row/column structure survives the provider, so the brief parses."""
    body = _gmail_body_text(_multipart(plain=BRIEF_TEXT))
    import re as _re

    rows = [
        [c.strip() for c in _re.split(r"\t|  {2,}", line) if c.strip()]
        for line in body.split("\n")
    ]
    data = [r for r in rows if len(r) >= 4 and r[-1] in
            {"normal", "non-working", "underperforming"}]
    assert len(data) == 2, f"brief rows did not parse: {rows!r}"


# ── html half ───────────────────────────────────────────────────────────────


def test_html_body_is_returned_as_raw_markup():
    """Both brief parsers run an HTML *table* parse first; "" retires it."""
    html = _gmail_html_body(_multipart(plain=BRIEF_TEXT, html=BRIEF_HTML))
    assert "<table>" in html, f"raw markup not returned: {html!r}"


def test_html_body_is_empty_for_a_text_only_message():
    assert _gmail_html_body(_multipart(plain=BRIEF_TEXT)) == ""


def test_html_only_message_still_yields_text():
    """No plain part -> fall back to stripped HTML rather than returning ""."""
    out = _gmail_body_text(_multipart(html="<p>Inverter 3 offline</p>"))
    assert "Inverter 3 offline" in out


def test_mailmessage_carries_both_halves_and_a_thread_id():
    """The protocol fields the O&M scripts read. Defaults must exist so a
    provider that populates none of them still constructs."""
    m = MailMessage(message_id="x")
    assert m.body == "" and m.html_body == "" and m.thread_id == ""
    m2 = MailMessage(message_id="x", body="b", html_body="<p>b</p>", thread_id="t")
    assert (m2.body, m2.html_body, m2.thread_id) == ("b", "<p>b</p>", "t")


# ── the O&M consumer's own adapter ──────────────────────────────────────────


def test_decode_body_returns_both_halves():
    """``1-parse-alsoEnergy.py::decode_body`` must hand BOTH halves on, or the
    HTML table path in ``_parse_brief_rows`` / ``process_format_b`` is dead."""
    from pathlib import Path

    path = (Path(__file__).resolve().parents[2]
            / "modules/om-manager/scripts/1-parse-alsoEnergy.py")
    src = path.read_text(encoding="utf-8")
    # Execute just the function under test — importing the module pulls in the
    # whole agent (DB, config, LLM).
    ns: dict = {}
    start = src.index("def decode_body(")
    end = src.index("\ndef ", start + 1)
    exec(compile(src[start:end], str(path), "exec"), ns)  # noqa: S102

    msg = MailMessage(message_id="x", body=BRIEF_TEXT, html_body=BRIEF_HTML)
    plain, html = ns["decode_body"](msg)
    assert plain == BRIEF_TEXT
    assert html == BRIEF_HTML, (
        "decode_body dropped the html half — the brief's table parser, which "
        "it tries FIRST as 'more reliable structure', can never run")
