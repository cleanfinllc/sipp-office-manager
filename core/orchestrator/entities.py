"""Entity resolution for the orchestrator — vendors, sites, invoice numbers.

The text-to-SQL analyst left every name to whatever ``ILIKE`` the model wrote,
and matched invoice numbers exactly. Measured against production 2026-12-02:

* ``ap.invoices`` spells one vendor four ways ("B-Z Volt Company",
  "B-ZVOLT COMPANY", "B-Z Volt", and "BZ Volt" in O&M costs), so a
  ``LIKE '%b-z volt%'`` misses half its rows;
* a question about invoice "48123A" got ``= '48123A'`` -> 0 rows -> "not
  processed", while 48213A (two digits transposed — the typo was in the bank
  payment memo) was filed and paid.

So: names are compared on a normalised KEY, every spelling a key covers is
returned, and an invoice number that is not found reports its NEAR MISSES
(one edit or one adjacent transposition) instead of "no".

Read-only. Nothing here writes.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from email.utils import parseaddr

from core.mail_text import CONSUMER_DOMAINS

# Corporate-form words carry no identity: "B-Z Volt Company" and
# "B-ZVOLT" are one vendor.
_SUFFIX_WORDS = {"company", "co", "inc", "incorporated", "llc", "l", "corp",
                 "corporation", "ltd", "the", "services", "service"}

# A number shorter than this has too many one-edit neighbours to be useful.
MIN_NEAR_MISS_LEN = 3


# ── invoice numbers ────────────────────────────────────────────────────────

_INV_PREFIX = re.compile(r"^(?:INVOICE|INV|NO|NUMBER)(?=[A-Z0-9])")


def normalize_invoice_number(value) -> str:
    """Upper-case alphanumerics, with an "INV"/"Invoice #" prefix dropped.

    ``"Inv. 48090"``, ``"INV.48090"`` and ``"48090"`` are one number;
    ``"48213-A"`` and ``"48213A"`` are one number.
    """
    s = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    stripped = _INV_PREFIX.sub("", s)
    return stripped if stripped else s


def edit_distance(a: str, b: str, limit: int = 2) -> int:
    """Optimal-string-alignment distance (Damerau-Levenshtein, adjacent swaps).

    Returns ``limit + 1`` as soon as the distance is known to exceed *limit*.
    """
    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: list[int] | None = None
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if (prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2]
                    and a[i - 2] == b[j - 1]):
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


def near_miss_kind(asked: str, found: str) -> str:
    """How *found* differs from *asked* by one edit ('' when it does not)."""
    a, b = normalize_invoice_number(asked), normalize_invoice_number(found)
    if not a or not b or a == b or min(len(a), len(b)) < MIN_NEAR_MISS_LEN:
        return ""
    if edit_distance(a, b, limit=1) != 1:
        return ""
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diff) == 2 and diff[1] == diff[0] + 1:
            return "transposed digits"
        return "one character different"
    return "one character missing" if len(a) > len(b) else "one extra character"


# ── vendors ────────────────────────────────────────────────────────────────

def vendor_key(name) -> str:
    """Identity key for a vendor name: lower-case, & -> and, punctuation and
    corporate-form words removed, spaces collapsed away."""
    s = str(name or "").lower().replace("&", " and ")
    words = re.split(r"[^a-z0-9]+", s)
    kept = [w for w in words if w and w not in _SUFFIX_WORDS]
    return "".join(kept) or "".join(w for w in words if w)


def email_domain(header) -> str:
    _display, addr = parseaddr(str(header or ""))
    addr = (addr or "").strip().lower()
    return addr.split("@", 1)[1] if "@" in addr else ""


@dataclass
class VendorMatch:
    key: str
    canonical: str                       # the best display name
    names: set[str] = field(default_factory=set)       # every spelling seen
    domains: set[str] = field(default_factory=set)     # their mail domains
    vendor_ids: set = field(default_factory=set)       # om.vendor_contacts ids

    def as_dict(self) -> dict:
        return {"key": self.key, "canonical": self.canonical,
                "names": sorted(self.names), "domains": sorted(self.domains),
                "vendor_ids": sorted(self.vendor_ids)}


@dataclass
class Resolution:
    query: str
    matches: list = field(default_factory=list)

    @property
    def unique(self):
        return self.matches[0] if len(self.matches) == 1 else None

    @property
    def ambiguous(self) -> bool:
        return len(self.matches) > 1


def internal_domains() -> set[str]:
    """The tenant's own mail domains — a message from one is OUR mail."""
    from core.config_loader import get_config
    out = set()
    tenant = get_config("tenant") or {}
    for value in (tenant.get("oauth_allowed_domain"), tenant.get("admin_email")):
        value = (value or "").strip().lower()
        if value:
            out.add(value.split("@")[-1])
    profile = get_config("company-profile") or {}
    for key in ("admin_email", "email", "notification_email"):
        value = (profile.get(key) or "").strip().lower()
        if "@" in value:
            out.add(value.split("@")[-1])
    return out


def vendor_candidates(om_conn, ap_conn) -> dict[str, VendorMatch]:
    """Every vendor spelling the platform holds, grouped by :func:`vendor_key`.

    Sources: ``om.vendor_contacts`` (the dispatch directory), ``ap.invoices``
    (names step 2 parsed, plus the sender's domain when it is not ours or a
    consumer provider), and ``om.invoice_history`` (O&M cost rows).
    """
    groups: dict[str, VendorMatch] = {}
    ours = internal_domains()

    def add(name, domain="", vendor_id=None, weight=0):
        key = vendor_key(name)
        if not key:
            return
        m = groups.get(key)
        if m is None:
            m = groups[key] = VendorMatch(key=key, canonical=str(name).strip())
        m.names.add(str(name).strip())
        if weight:  # the dispatch directory's spelling wins the display name
            m.canonical = str(name).strip()
        if domain and domain not in ours and domain not in CONSUMER_DOMAINS:
            m.domains.add(domain)
        if vendor_id is not None:
            m.vendor_ids.add(vendor_id)

    if om_conn is not None:
        for r in om_conn.execute(
                "SELECT vendor_id, company_name, dispatch_email FROM vendor_contacts"
        ).fetchall():
            add(r["company_name"], email_domain(r["dispatch_email"]),
                r["vendor_id"], weight=1)
        for r in om_conn.execute(
                "SELECT DISTINCT vendor_name FROM invoice_history "
                "WHERE vendor_name IS NOT NULL").fetchall():
            add(r["vendor_name"])
    if ap_conn is not None:
        for r in ap_conn.execute(
                "SELECT DISTINCT vendor_name, email_sender FROM invoices "
                "WHERE vendor_name IS NOT NULL").fetchall():
            add(r["vendor_name"], email_domain(r["email_sender"]))
    return groups


def resolve_vendor(text: str, candidates: dict[str, VendorMatch]) -> Resolution:
    """Vendors a free-text mention could mean.

    Exact key match wins. Otherwise containment either way (keys of 4+
    characters), then a close spelling (ratio >= 0.85). Several matches are
    returned as an ambiguity for a human, never silently narrowed.
    """
    res = Resolution(query=text)
    key = vendor_key(text)
    if not key:
        return res
    if key in candidates:
        res.matches = [candidates[key]]
        return res
    contained = [m for k, m in candidates.items()
                 if len(key) >= 4 and len(k) >= 4 and (key in k or k in key)]
    if contained:
        res.matches = sorted(contained, key=lambda m: m.key)
        return res
    close = [(difflib.SequenceMatcher(None, key, k).ratio(), m)
             for k, m in candidates.items()]
    best = sorted((c for c in close if c[0] >= 0.85), key=lambda c: -c[0])
    res.matches = [m for _r, m in best[:3]]
    return res


# ── sites ──────────────────────────────────────────────────────────────────

def resolve_site(om_conn, text: str) -> dict | None:
    """``{site_id, project_co, ae_site_names}`` for a site mention, or None.

    Wraps :func:`core.site_resolver.resolve_site` (the one site resolver: a
    match only when UNIQUE), then falls back to the AlsoEnergy site names in
    ``inverter_registry`` under the same uniqueness rule.
    """
    from core.site_resolver import resolve_site as _resolve

    site_id, name = _resolve(om_conn, text or "")
    if site_id is None:
        hint = " ".join((text or "").lower().split())
        if len(hint) < 4:
            return None
        rows = om_conn.execute(
            "SELECT DISTINCT site_id, ae_site_name FROM inverter_registry "
            "WHERE site_id IS NOT NULL").fetchall()
        hits = {r["site_id"] for r in rows if hint in (r["ae_site_name"] or "").lower()}
        if len(hits) != 1:
            return None
        site_id = hits.pop()
        row = om_conn.execute("SELECT project_co FROM site_registry WHERE site_id = ?",
                              (site_id,)).fetchone()
        name = row["project_co"] if row else None
    ae_names = sorted({r["ae_site_name"] for r in om_conn.execute(
        "SELECT DISTINCT ae_site_name FROM inverter_registry WHERE site_id = ?",
        (site_id,)).fetchall() if r["ae_site_name"]})
    return {"site_id": site_id, "project_co": name, "ae_site_names": ae_names}
