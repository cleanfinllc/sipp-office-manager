"""Mail text helpers shared by every O&M script that reads vendor mail (D6).

Two rules lived in ``6-vendor-reports.py`` / ``7-vendor-correspondence.py`` and
were missing from ``4-monitor-threads.py``, which therefore read quoted history
as new text: every reply that quoted our dispatch ("provide a written quote",
"cost items over $500 require written approval") looked like a $500 quote.
"""
from __future__ import annotations

import re
from email.utils import parseaddr

#: An email DOMAIN is not a vendor identity on a consumer provider — two
#: vendors here share yahoo.com and two share gmail.com. On these, match the
#: exact address only.
CONSUMER_DOMAINS = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com",
                    "aol.com", "icloud.com", "live.com", "msn.com", "me.com"}


def strip_quoted_history(text: str) -> str:
    """Drop the quoted history so only the NEW message is judged.

    Without this, a one-line "Thanks!" inherits the original problem
    description from the quote block and reads as a fresh report; a reply that
    quotes our dispatch inherits its dollar amounts. Whitespace is collapsed to
    single spaces — callers that need line structure must not use this.
    """
    out = []
    for line in (text or "").splitlines():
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


_RELAY_RE = re.compile(r"""^\s*['"]?(?P<name>.+?)['"]?\s+via\s+""", re.I)


def relay_original_name(from_header: str) -> str:
    """The original sender's name behind a Google Group relay.

    A group rewrites From to ``'Acme Pest' via Operations
    <operations@<tenant-domain>>``; the address is ours, the name is theirs.
    """
    display, _addr = parseaddr(from_header or "")
    m = _RELAY_RE.match(display or "")
    return m.group("name").strip() if m else ""


def vendor_identity(vendor_id, company_name, dispatch_email, specialty="") -> dict:
    """The dict shape :func:`vendor_for_sender` matches against."""
    addr = (dispatch_email or "").strip().lower()
    domain = addr.split("@")[-1] if "@" in addr else ""
    return {"vendor_id": vendor_id,
            "company_name": (company_name or "").strip(),
            "specialty": specialty or "",
            "address": addr,
            "domain": domain,
            "consumer": domain in CONSUMER_DOMAINS}


def vendor_for_sender(from_header: str, vendors: list[dict]) -> dict | None:
    """Which vendor sent this message, or None.

    Order: exact address; domain suffix (``svc-mailer.acmepest.example``
    is Acme Pest) unless the domain is a consumer provider; then a Google
    Group relay matched on the original sender's name.
    """
    _display, addr = parseaddr(from_header or "")
    addr = (addr or "").strip().lower()
    domain = addr.split("@")[-1] if "@" in addr else ""
    for v in vendors:
        if v["address"] and addr == v["address"]:
            return v
    if domain and domain not in CONSUMER_DOMAINS:
        for v in vendors:
            if v["domain"] and not v["consumer"] and (
                    domain == v["domain"] or domain.endswith("." + v["domain"])):
                return v
    name = relay_original_name(from_header).lower()
    if name:
        for v in vendors:
            cn = v["company_name"].lower()
            if cn and (cn == name or cn in name or name in cn):
                return v
    return None
