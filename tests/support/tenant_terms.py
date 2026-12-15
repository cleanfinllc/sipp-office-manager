"""This deployment's private identifiers, DERIVED from ``config/local``.

The tracked guard used to be a fixed regex of three literals in
``.gitleaks.toml``, so the tree "passed" while 154 tracked files named the
tenant's LLCs, sites and vendors. A literal list can only ever know the names
someone remembered to type into it. This module reads the real tenant config
instead, so every new LLC, site, vendor or contact is covered the moment it is
configured.

It returns nothing on a clean checkout (no ``config/local``), so the guards
that use it run wherever tenant config exists and skip elsewhere — the public
repository cannot hold the list without becoming the leak.

Third parties that are public products rather than this tenant's
relationships — banks, monitoring OEMs, utilities — are not collected: naming
"Chase" or "Enphase" in code says nothing about whose code it is.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "config" / "local"

# Leaf keys whose string values name this tenant, its entities, sites,
# counterparties or people.
NAME_KEYS = frozenset({
    "company_name", "company_short", "legal_name", "short_name", "display_name",
    "monitoring_system_name", "site_label", "lessor", "lender", "counterparty",
    "investor_name", "sponsor_name", "holdco", "contact_name", "admin_name",
    "customer", "project_co", "entity", "entity_id", "payee", "reserve_name",
    "default_llc_name", "tenant_id", "gcp_project_id", "gcp_deploy_account",
    "oauth_allowed_domain", "gdrive_base_folder", "website", "company_address",
    "site_address", "admin_email", "notification_email", "from_email",
    "sender_email", "dispatch_email", "gmail_delegated_user", "summary_to",
    "summary_from", "account", "invoice_sender", "sender_name", "logo_text",
    "invoice_name_aliases", "aliases", "operating_account_name",
    "control_account_name", "escrow_account_name", "ae_site_name",
    "base_path", "mipa", "site", "statements_dir", "staging_dir",
})
# Maps whose KEYS are tenant names (LLC aliases, site names, vendor folders).
NAME_KEYED_MAPS = frozenset({
    "llc_aliases", "vendor_map", "llcs", "corporate_entities",
    "invoice_project_name_map", "invoice_to_llc", "_all_ae_site_names",
})
# Whole files whose top-level keys/values are site/LLC names.
NAME_FILES = frozenset({"ae-site-map.json", "site-to-llc.json"})

SKIP_FILES = frozenset({"plaid-config.json", "office-config.json",
                        "llm.json", "storage.json"})
SKIP_DIRS = frozenset({"statement-migration"})

CONSUMER_DOMAINS = frozenset({"gmail.com", "googlemail.com", "outlook.com",
                              "hotmail.com", "yahoo.com", "icloud.com",
                              "example.com"})

# Tokens that occur inside tenant names but are ordinary vocabulary.
def _local_generic() -> set[str]:
    """Extra ordinary words for THIS tenant's names, from the gitignored
    ``config/local/tenant-scan-generic.json`` (a JSON list).

    A tenant whose site is named after an ordinary word needs that word ignored, or the
    scan flags every ordinary use of it. That word is still a fragment of a
    private name, so it is kept beside the names and not in this file.
    """
    try:
        data = json.loads((LOCAL / "tenant-scan-generic.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(w).lower() for w in data if isinstance(w, str)} if isinstance(data, list) else set()


_BASE_GENERIC = """
    solar energy power capital holdings holding partners partner services
    service electric electrical company group management project projects
    street avenue north south east west county city school schools district
    water center centre police station annex house field fields valley park
    lake river ranch farms farm unified community college university church
    office offices storage battery systems system portfolio portfolios
    operations operating control escrow account accounts reserve reserves
    invoice invoices statement statements renewable renewables america
    american national federal california texas florida colorado nevada
    arizona oregon washington utility utilities public private limited
    investments investment finance financial funding fund trust bank
    international global industries industrial technologies technology
    maintenance contractor contractors construction engineering consulting
    landscaping roofing cleaning washing water treatment plant facility
    facilities building buildings airport transit library hospital medical
    health clinic police sheriff municipal village township borough springs
    heights hills grove creek point harbor beach island mountain agent
    agents admin notes default customer customers vendor vendors shared
    drive drives folder folders inbox archive monthly daily weekly central
    design first lease leasing leases manager master overall state supply
    support entity holdco entities site sites senior middle elementary high
    academy charter union valley mesa grand royal pacific atlantic western
    eastern northern southern coast coastal desert sierra summit crest view
    plaza square market markets main second third fourth fifth new old
    general schedule equipment residential plus corporate corporation
    """.split()
GENERIC = frozenset(w.lower() for w in _BASE_GENERIC) | frozenset(_local_generic())
# A person's name counts only whole: a first name alone is not an identifier.
PERSON_KEYS = frozenset({"contact_name", "admin_name", "sender_name"})

_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_EMAIL = re.compile(r"[\w.+-]+@([\w-]+\.[\w.-]+)")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _walk(data, out: set[str], persons: set[str], name_map: bool = False):
    if isinstance(data, dict):
        for key, value in data.items():
            # snake_case keys are config structure ("site_to_llc"), not names
            if (name_map and isinstance(key, str) and not key.startswith("_")
                    and not re.fullmatch(r"[a-z0-9_]+", key)):
                out.add(key)
            if key in NAME_KEYS:
                bucket = persons if key in PERSON_KEYS else out
                bucket.update(_strings(value))
            _walk(value, out, persons, name_map=key in NAME_KEYED_MAPS)
    elif isinstance(data, list):
        for item in data:
            _walk(item, out, persons)


def _usable(term: str) -> bool:
    t = term.strip()
    # Four characters only for a pure acronym ("NVSD"): a shorter alias also
    # spells ordinary prose.
    # snake_case values are ids ("entity_001", "lease_reserve") — the
    # sanitized templates use exactly these, so they identify nobody.
    if re.fullmatch(r"[a-z0-9_]+", t) and "_" in t:
        return False
    return ((len(t) >= 5 or (len(t) == 4 and t.isalpha()))
            and "CHANGE_ME" not in t and not t.isdigit()
            and t.lower() not in GENERIC and not t.startswith(("$", "{", "/")))


# Platforms the code INTEGRATES with by name (a monitoring API client, a bank
# portal the downloader logs into). Naming them is what the integration is,
# not a disclosure of whose code this is. Banks and providers are read from the
# tenant's own config so a new integration is excluded the same way.
INTEGRATIONS = frozenset({"alsoenergy", "powertrack", "enphase", "tesla", "sma",
                          "solaredge", "plaid", "quickbooks", "incorp"})


def _integration_names() -> set[str]:
    names = set(INTEGRATIONS)
    for rel, path in (("banks.json", ("banks",)),
                      ("modules/bank-downloader/bank-config.json", ("banks",)),
                      ("modules/cash-management/bank-config.json", ("banks",)),
                      ("energy-sources.json", ("providers",))):
        try:
            data = json.loads((LOCAL / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        node = data
        for key in path:
            node = node.get(key, {}) if isinstance(node, dict) else {}
        items = node.values() if isinstance(node, dict) else node
        if isinstance(node, dict):
            names.update(k.lower() for k in node)
        for item in items if isinstance(items, (list, type({}.values()))) else []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.add(item["name"].lower())
                names.update(t.lower() for t in _SPLIT.split(item["name"]) if len(t) >= 4)
    return names


def _publisher_names() -> set[str]:
    """The project's copyright holder, read from ``LICENSE``.

    The publisher is named in the open on purpose (LICENSE, README, the
    dashboard's "An AI agent by ..." colophon). When the publisher is ALSO one
    of the tenant's portfolios, its name is in ``config/local`` and would be
    flagged as a leak. Only the holder's full name and its distinctive short
    form are exempt — derived from the licence, never typed here.
    """
    try:
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    except OSError:
        return set()
    m = re.search(r"Copyright \(c\) \d{4}(?:-\d{4})? (.+)", text)
    if not m:
        return set()
    holder = m.group(1).strip()
    short = re.sub(r",?\s+(LLC|Inc\.?|Ltd\.?|Corp\.?)$", "", holder)
    return {holder.lower(), short.lower()}


def _extra_terms() -> set[str]:
    """Private names config does not hold, from the gitignored
    ``config/local/tenant-scan-extra-terms.json`` (a JSON list of strings).

    Config names the LLCs, sites and dispatch vendors. It does not name the law
    firm on an AP invoice, a vendor's technician, a facility inside a site, or
    an invoice number quoted in an incident note — those live in the databases
    and the mailbox, and several reached the public tree through comments and
    test fixtures (2026-12-08). An operator lists them here as they are found;
    entries are matched as written, digits included.
    """
    try:
        data = json.loads((LOCAL / "tenant-scan-extra-terms.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {s.strip() for s in data if isinstance(s, str) and len(s.strip()) >= 4}


def _identity_terms() -> set[str]:
    """The tenant's own short names and its operator's name.

    ``_usable`` drops anything under four letters so a three-letter alias
    cannot flag ordinary prose. The tenant id and short company name
    are the exception: a three-letter tenant id ("abc") sat in 179 places in
    the tracked tree, stack defaults and label fixtures included, while this
    scanner was green. The admin mailbox's local part names a person
    ("first.last"), and those tokens are collected as whole words too.
    """
    out: set[str] = set()
    try:
        tenant = json.loads((LOCAL / "tenant.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    for key in ("tenant_id", "company_short"):
        value = str(tenant.get(key) or "").strip()
        if len(value) >= 3 and value.isalnum() and "CHANGE_ME" not in value:
            out.add(value)
    for key in ("admin_email", "gmail_delegated_user", "gcp_deploy_account"):
        local = str(tenant.get(key) or "").split("@", 1)[0]
        out.update(t for t in _SPLIT.split(local)
                   if len(t) >= 4 and t.isalpha() and t.lower() not in GENERIC)
    return out


@lru_cache(maxsize=1)
def tenant_terms() -> frozenset[str]:
    """Every private identifier in ``config/local`` — whole names, distinctive
    name tokens, e-mail addresses and the tenant's own domains. Empty when
    there is no local tier."""
    if not LOCAL.is_dir():
        return frozenset()
    raw: set[str] = set()
    persons: set[str] = set()
    for path in sorted(LOCAL.rglob("*.json")):
        if path.name in SKIP_FILES or SKIP_DIRS & set(path.parts):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        _walk(data, raw, persons, name_map=path.name in NAME_FILES)

    integrations = _integration_names()
    terms: set[str] = _identity_terms()
    terms |= {p.strip() for p in persons
                       if _usable(p) and " " in p.strip()}
    for value in raw | persons:
        value = value.strip()
        for domain in _EMAIL.findall(value):
            if domain.lower() not in CONSUMER_DOMAINS:
                terms.add(domain.lower())
        if not _usable(value):
            continue
        if value in persons:
            continue
        terms.add(value)
        if "@" in value or "/" in value:
            continue
        for token in _SPLIT.split(value):
            if len(token) >= 5 and not token.isdigit() and token.lower() not in GENERIC:
                terms.add(token)
    publisher = _publisher_names()
    terms |= _extra_terms()
    return frozenset(t for t in terms
                     if t.lower() not in integrations
                     and t.lower() not in publisher
                     and not any(t.lower().endswith(("@" + i, "@" + i + ".com"))
                                 or t.lower() == i + ".com" for i in integrations))


# The escaped form of a run of spaces inside a term, and what may stand there
# in a file: whitespace, a line break, and the comment leader that follows it.
_GAP = re.compile(r"(?:\\ )+")
_WRAP = r"(?:[\s#*/>|_-]|&nbsp;)+"


@lru_cache(maxsize=1)
def tenant_pattern() -> re.Pattern | None:
    terms = tenant_terms()
    if not terms:
        return None
    # A name is still the name when a comment or a paragraph wraps inside it:
    # "Pine\n# Hollow" read as two harmless words to a literal match, and a
    # tenant site name sat in two tracked files that way until 2026-12-08.
    alternatives = sorted((_GAP.sub(lambda _m: _WRAP, re.escape(t)) for t in terms),
                          key=len, reverse=True)
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(alternatives) + r")(?![A-Za-z0-9])",
                      re.I)


def find_terms(text: str) -> set[str]:
    """The tenant identifiers present in ``text`` (case-insensitive)."""
    pattern = tenant_pattern()
    if pattern is None:
        return set()
    return {m.group(0) for m in pattern.finditer(text)}


_ACCOUNT_KEY = re.compile(r"(acct|account_number|account_ref|routing)", re.I)


def _collect_accounts(data, out: set[str]):
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and _ACCOUNT_KEY.search(key) and not key.startswith("_"):
                for v in _strings(value) if not isinstance(value, (int, float)) else [str(value)]:
                    digits = re.sub(r"\D", "", str(v))
                    if len(digits) >= 6:
                        out.add(digits)
            _collect_accounts(value, out)
    elif isinstance(data, list):
        for item in data:
            _collect_accounts(item, out)


@lru_cache(maxsize=1)
def account_numbers() -> frozenset[str]:
    """Full bank/loan account numbers (6+ digits) configured in config/local.

    Names are not the only private identifier: the bank-OCR prompt quoted three
    real account numbers as "format examples" until 2026-11-12."""
    if not LOCAL.is_dir():
        return frozenset()
    out: set[str] = set()
    for path in sorted(LOCAL.rglob("*.json")):
        if path.name in SKIP_FILES or SKIP_DIRS & set(path.parts):
            continue
        try:
            _collect_accounts(json.loads(path.read_text(encoding="utf-8")), out)
        except (OSError, ValueError):
            continue
    return frozenset(out)


def find_account_numbers(text: str) -> set[str]:
    nums = account_numbers()
    if not nums:
        return set()
    return {m.group(0) for m in re.finditer(r"(?<!\d)\d{6,}(?!\d)", text) if m.group(0) in nums}


# ═════════════════════════════════════════════════════════════════════════════
# What a name scan cannot see (added 2026-12-14)
#
# The first public tree passed every check above and still carried three real
# site names (inside PDF fixtures, which were never read as text), thirteen real
# site locations (each moved by one constant offset, so no number matched),
# five real account suffixes (four digits, below the six-digit account rule), a
# real reserve balance (written 12_345.67 while the private list said
# "12,345.67") and a vendor's everyday short name (the config holds the long
# one). Each helper below closes one of those gaps and is pure where it can be,
# so it is tested with made-up data in test_tenant_scan_helpers.py.
# ═════════════════════════════════════════════════════════════════════════════

DOCUMENT_SUFFIXES = frozenset({".pdf", ".docx", ".xlsx", ".pptx"})


def document_text(path: Path) -> str:
    """The text a reader sees in a PDF or Office file, plus its metadata.

    A compressed document holds no searchable name in its bytes, so reading it
    "as text" finds nothing whatever it says. Raises when the file cannot be
    read: a document nobody could open has not been checked.
    """
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            import fitz  # PyMuPDF
        except ImportError:
            fitz = None
        if fitz is not None:
            with fitz.open(path) as doc:
                parts = [page.get_text() for page in doc]
                parts += [str(v) for v in (doc.metadata or {}).values() if v]
            return "\n".join(parts)
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            parts = [page.extract_text() or "" for page in pdf.pages]
            parts += [str(v) for v in (pdf.metadata or {}).values() if v]
        return "\n".join(parts)
    if suffix in {".docx", ".xlsx", ".pptx"}:
        import html
        import zipfile
        parts = []
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if name.endswith((".xml", ".rels")):
                    xml = z.read(name).decode("utf-8", "replace")
                    parts.append(html.unescape(re.sub(r"<[^>]+>", " ", xml)))
        return "\n".join(parts)
    raise ValueError(f"not a document type this scan reads: {path.name}")


# ── short forms of a long name ───────────────────────────────────────────────

# Words that sit beside a short token in a name and identify nobody.
_PHRASE_STOP = frozenset("""llc inc ltd corp co lp llp pllc na the of and for at in on by
    to st ave rd dr blvd hwy ste no po box dba fbo attn usa us""".split())


def _phrase_token_ok(token: str) -> bool:
    return (len(token) >= 2 and not token.isdigit()
            and token.lower() not in _PHRASE_STOP)


def short_phrases_of(names) -> set[str]:
    """Two-word pieces of multi-word names that carry a SHORT distinctive word.

    ``tenant_terms`` keeps whole names and their words of five letters or more,
    so "Keystone Electric" is found but a vendor configured as "AB Electrical
    Services Inc" and written everywhere as "AB Electrical" is not: "AB" is too
    short to stand alone and "Electrical" is ordinary. The adjacent pair is the
    name people use. A pair qualifies when one word is 2-4 characters and not
    ordinary, and its neighbour is a real word (not "LLC", "of", a number).
    """
    out: set[str] = set()
    for name in names:
        if "@" in name or "/" in name or "\\" in name:
            continue
        tokens = [t for t in _SPLIT.split(name) if t]
        for a, b in zip(tokens, tokens[1:]):
            if not (_phrase_token_ok(a) and _phrase_token_ok(b)):
                continue
            short = [t for t in (a, b) if len(t) <= 4 and t.lower() not in GENERIC
                     and t.lower() not in _PHRASE_VOCAB]
            if not short:
                continue
            # two short ordinary-looking lowercase words ("pay by") name nobody
            if all(t.islower() for t in (a, b)):
                continue
            out.add(f"{a} {b}")
    return out


def phrases_pattern(phrases) -> re.Pattern | None:
    """Case-SENSITIVE on purpose, in the name's own casing and in capitals.

    A short pair is often industry vocabulary in lower case ("DG solar" is
    distributed-generation solar); as a capitalised pair it is a name.
    """
    alts = set()
    for p in phrases:
        for form in (p, p.upper()):
            alts.add(_GAP.sub(lambda _m: _WRAP, re.escape(form)))
    if not alts:
        return None
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(sorted(alts, key=len, reverse=True))
                      + r")(?![A-Za-z0-9])")


# Keys whose values are the NAME of an entity, a site or a counterparty. An
# address, a folder path or a mailbox also holds words, but its pairs are
# places and labels ("Los Angeles", "Monthly Billing"), not anyone's short name.
PHRASE_KEYS = frozenset({
    "company_name", "company_short", "legal_name", "short_name", "display_name",
    "monitoring_system_name", "site_label", "lessor", "lender", "counterparty",
    "investor_name", "sponsor_name", "holdco", "customer", "project_co", "entity",
    "payee", "default_llc_name", "invoice_name_aliases", "aliases", "ae_site_name",
    "site", "vendor_name", "name",
})
# Short words of the trade. Beside an ordinary word they are a description
# ("PPA Invoice"), not a name; tenant-specific ones go in the private
# tenant-scan-generic.json like any other ordinary word.
_PHRASE_VOCAB = frozenset("""ppa bess rec srec kw kwh mw mwh ac dc pv epc itc ap ar pm
    om inv qbo ach tax fee fees net due pay bill term loan note""".split())


def _named(data, out: set[str], name_map: bool = False):
    if isinstance(data, dict):
        for key, value in data.items():
            if (name_map and isinstance(key, str) and not key.startswith("_")
                    and not re.fullmatch(r"[a-z0-9_]+", key)):
                out.add(key)
            if key in PHRASE_KEYS:
                out.update(_strings(value))
            _named(value, out, name_map=key in NAME_KEYED_MAPS)
    elif isinstance(data, list):
        for item in data:
            _named(item, out)


@lru_cache(maxsize=1)
def tenant_names() -> frozenset[str]:
    """Multi-word entity, site and counterparty names from config/local.

    The private extra-terms list is not a source: its entries are matched as
    written, and a sentence quoted there ("Quote for the roof job") would make
    every two-word piece of it a "name".
    """
    if not LOCAL.is_dir():
        return frozenset()
    raw: set[str] = set()
    for path in sorted(LOCAL.rglob("*.json")):
        if (path.name in SKIP_FILES or SKIP_DIRS & set(path.parts)
                or path.name.startswith("tenant-scan-")):
            continue
        try:
            _named(json.loads(path.read_text(encoding="utf-8")), raw,
                   name_map=path.name in NAME_FILES)
        except (OSError, ValueError):
            continue
    skip = _integration_names() | _publisher_names()
    return frozenset(n.strip() for n in raw
                     if " " in n.strip() and "CHANGE_ME" not in n and n.strip().lower() not in skip)


@lru_cache(maxsize=1)
def _tenant_phrases_pattern():
    integrations = _integration_names()
    phrases = {p for p in short_phrases_of(tenant_names())
               if not any(t.lower() in integrations for t in p.split(" "))}
    return phrases_pattern(phrases)


def find_short_phrases(text: str) -> set[str]:
    pattern = _tenant_phrases_pattern()
    return {m.group(0) for m in pattern.finditer(text)} if pattern else set()


# ── figures ──────────────────────────────────────────────────────────────────

_NUMBER = re.compile(r"(?<![\w.])\$?(\d[\d,_]*(?:\.\d+)?)(?![\w])")
_NUMBER_SHAPE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d[\d_]*(?:\.\d+)?")


def canonical_number(raw) -> str | None:
    """One spelling for a figure however it was typed: 12,345.50 = 12_345.5."""
    from decimal import Decimal, InvalidOperation
    try:
        d = abs(Decimal(str(raw).replace(",", "").replace("_", "").replace("$", "").strip()))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    return format(d.normalize(), "f")


def is_distinctive_figure(canon: str) -> bool:
    """A figure specific enough that seeing it again is not a coincidence.

    Round numbers, small numbers and years are everywhere. A decimal with four
    or more significant digits, or a whole number of at least 10,000 with four
    (100,000 with three), is a measurement or an amount from somewhere.
    """
    from decimal import Decimal
    value = Decimal(canon)
    if value == 0:
        return False
    significant = len(canon.replace(".", "").strip("0"))
    if "." in canon:
        return significant >= 4 and value >= 10
    return (significant >= 4 and value >= 10000) or (significant >= 3 and value >= 100000)


def _numbers_in(data, out: set[str], skip_keys=frozenset()):
    if isinstance(data, dict):
        for key, value in data.items():
            if key in skip_keys:
                continue
            _numbers_in(value, out, skip_keys)
    elif isinstance(data, list):
        for item in data:
            _numbers_in(item, out, skip_keys)
    elif isinstance(data, (int, float)) and not isinstance(data, bool):
        c = canonical_number(repr(data))
        if c:
            out.add(c)
    elif isinstance(data, str) and re.fullmatch(r"\$?\d[\d,_]*(?:\.\d+)?", data.strip()):
        c = canonical_number(data)
        if c:
            out.add(c)


_COORD_KEYS = frozenset({"latitude", "longitude", "lat", "lon", "lng", "long"})
# Config holding amounts and measurements that describe the tenant's deals and
# assets. Bank and provider settings (timeouts, ports, ids) are not figures.
FIGURE_FILES = frozenset({
    "entities.json", "leases.json", "debt.json", "reserves.json", "contracts.json",
    "tax-equity.json", "sites.json", "portfolios.json", "production-baseline.json",
    "ppa-rates.json", "budgets.json", "storage-assets.json",
})


def _template_numbers() -> set[str]:
    """Numbers the tracked templates already show: defaults, not disclosures."""
    out: set[str] = set()
    for path in list((ROOT / "config").glob("*.json")) + list((ROOT / "config" / "examples").glob("*.json")):
        try:
            _numbers_in(json.loads(path.read_text(encoding="utf-8")), out)
        except (OSError, ValueError):
            continue
    return out


@lru_cache(maxsize=1)
def tenant_figures() -> frozenset[str]:
    """Distinctive amounts and measurements from the deal and asset config,
    plus any figure an operator listed in the private extra-terms file."""
    if not LOCAL.is_dir():
        return frozenset()
    found: set[str] = set()
    for path in sorted(LOCAL.glob("*.json")):
        if path.name not in FIGURE_FILES:
            continue
        try:
            _numbers_in(json.loads(path.read_text(encoding="utf-8")), found, _COORD_KEYS)
        except (OSError, ValueError):
            continue
    found -= _template_numbers()
    for term in _extra_terms():
        if re.fullmatch(r"\$?\d[\d,_]*(?:\.\d+)?", term):
            c = canonical_number(term)
            if c:
                found.add(c)
    return frozenset(c for c in found if is_distinctive_figure(c))


def figures_in(text: str, figures) -> set[str]:
    """Figures from ``figures`` written in ``text`` in any digit grouping."""
    hits = set()
    for m in _NUMBER.finditer(text):
        token = m.group(1).rstrip(",_")
        if not _NUMBER_SHAPE.fullmatch(token):
            continue
        if canonical_number(token) in figures:
            hits.add(token)
    return hits


def find_figures(text: str) -> set[str]:
    figures = tenant_figures()
    return figures_in(text, figures) if figures else set()


# ── locations ────────────────────────────────────────────────────────────────

_PAIR = re.compile(r"(?<![\w.])(-?\d{1,3}\.\d{2,})\s*,\s*(-?\d{1,3}\.\d{2,})(?![\w.])")
_KEYED = re.compile(
    r"lat(?:itude)?[\"']?\s*[:=]\s*(-?\d{1,3}(?:\.\d+)?)[^\n]{0,80}?"
    r"(?:lon|lng|long)(?:gitude)?[\"']?\s*[:=]\s*(-?\d{1,3}(?:\.\d+)?)", re.I | re.S)


def coordinate_pairs(text: str) -> set[tuple[float, float]]:
    """(lat, lon) pairs written in ``text``: "34.05, -118.25" or keyed fields."""
    out = set()
    for pattern in (_PAIR, _KEYED):
        for m in pattern.finditer(text):
            lat, lon = float(m.group(1)), float(m.group(2))
            if abs(lat) <= 90 and abs(lon) <= 180 and (abs(lat) >= 1 or abs(lon) >= 1):
                out.add((lat, lon))
    return out


def _coords_in(data, out: set[tuple[float, float]]):
    if isinstance(data, dict):
        lat = next((data[k] for k in ("latitude", "lat") if isinstance(data.get(k), (int, float))), None)
        lon = next((data[k] for k in ("longitude", "lon", "lng", "long")
                    if isinstance(data.get(k), (int, float))), None)
        if lat is not None and lon is not None and (lat or lon):
            out.add((float(lat), float(lon)))
        for value in data.values():
            _coords_in(value, out)
    elif isinstance(data, list):
        for item in data:
            _coords_in(item, out)


@lru_cache(maxsize=1)
def site_coordinates() -> frozenset[tuple[float, float]]:
    if not LOCAL.is_dir():
        return frozenset()
    out: set[tuple[float, float]] = set()
    for path in sorted(LOCAL.rglob("*.json")):
        if SKIP_DIRS & set(path.parts):
            continue
        try:
            _coords_in(json.loads(path.read_text(encoding="utf-8")), out)
        except (OSError, ValueError):
            continue
    return frozenset(out)


NEAR_DEGREES = 0.05        # about 5 km: a point this close IS the site


def near_a_site(points, sites, within: float = NEAR_DEGREES) -> set[tuple[float, float]]:
    return {p for p in points
            if any(abs(p[0] - s[0]) <= within and abs(p[1] - s[1]) <= within for s in sites)}


def shifted_copies(points, sites, minimum: int = 3, grain: float = 0.001) -> list[dict]:
    """Offsets that carry ``minimum`` or more of ``points`` onto distinct sites.

    Adding one constant to every real latitude and longitude keeps the shape of
    the portfolio, and the constant falls out of any two points: a fixture built
    that way is the real map. One point matching one site under some offset
    proves nothing (any two points differ by something), three under the SAME
    offset is not chance.
    """
    from collections import defaultdict
    buckets: dict[tuple[int, int], set] = defaultdict(set)
    for p in points:
        for s in sites:
            key = (round((p[0] - s[0]) / grain), round((p[1] - s[1]) / grain))
            buckets[key].add((p, s))
    found = []
    seen: set[frozenset] = set()
    for (i, j) in list(buckets):
        pairs = set()
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                pairs |= buckets.get((i + di, j + dj), set())
        moved = {p for p, _ in pairs}
        onto = {s for _, s in pairs}
        if len(moved) >= minimum and len(onto) >= minimum:
            tag = frozenset(moved)
            if tag not in seen:
                seen.add(tag)
                found.append({"offset": (round(i * grain, 3), round(j * grain, 3)),
                              "points": len(moved), "sites": len(onto)})
    return found


# ── account suffixes ─────────────────────────────────────────────────────────

_MASKED = re.compile(r"(?<![A-Za-z0-9])(?:[xX*•]+|\.{3}|…)\s?(\d{4})(?!\d)")


def _suffixes_in(data, out: set[str]):
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and not key.startswith("_") and (
                    _ACCOUNT_KEY.search(key) or re.search(r"last4|mask", key, re.I)):
                values = [str(value)] if isinstance(value, (int, float)) else list(_strings(value))
                for v in values:
                    digits = re.sub(r"\D", "", v)
                    if len(digits) >= 4 and "CHANGE_ME" not in v:
                        out.add(digits[-4:])
            _suffixes_in(value, out)
    elif isinstance(data, list):
        for item in data:
            _suffixes_in(item, out)
    elif isinstance(data, str):
        out.update(m.group(1) for m in _MASKED.finditer(data))


@lru_cache(maxsize=1)
def account_suffixes() -> frozenset[str]:
    """The last four digits of every configured account, and of every masked
    account ("x1234") written anywhere in config/local."""
    if not LOCAL.is_dir():
        return frozenset()
    out: set[str] = set()
    for path in sorted(LOCAL.rglob("*.json")):
        if path.name in SKIP_FILES or SKIP_DIRS & set(path.parts):
            continue
        try:
            _suffixes_in(json.loads(path.read_text(encoding="utf-8")), out)
        except (OSError, ValueError):
            continue
    # An account that exists only in the bank's own records (a statement folder
    # named after it, a deposit's source file) is not in config: the operator
    # lists it in the private extra-terms file as "x1234" or "1234".
    for term in _extra_terms():
        m = re.fullmatch(r"[xX*]*(\d{4})", term)
        if m:
            out.add(m.group(1))
    return frozenset(out)


_SUFFIX_CONTEXT = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:[xX*•]+|\.{3}|…)\s?"                  # x1234  ****1234  ...1234
    r"|(?:(?:acct|account)(?:\s*(?:number|num|no))?|ending(?:\s+in)?|last\s?4|last[- ]four|mask|dda)\W{0,12}"
    r"|[\"'])"                                                    # "1234" as a key or value
    r"(\d{4})(?!\d)", re.I)


def suffixes_in(text: str, suffixes) -> set[str]:
    """Four-digit account endings from ``suffixes`` written the way an account
    is written: masked, after "account"/"ending in", or as a quoted key."""
    return {m.group(1) for m in _SUFFIX_CONTEXT.finditer(text) if m.group(1) in suffixes}


def find_account_suffixes(text: str) -> set[str]:
    suffixes = account_suffixes()
    return suffixes_in(text, suffixes) if suffixes else set()


# ── a template that is the tenant's config with the names taken out ─────────
#
# The example configs listed the real entities in their real order under
# CHANGE_ME names: the same count of sites per entity, the same inverter count
# on every site, each system size and price rounded by a few percent, each
# vendor's trade and assignments. No name and no exact figure appears in such
# a file, so every check above passes it. What gives it away is position: the
# Nth record of the template tracks the Nth record of the real file.

def _record_lists(data, path=""):
    """(path, [dict, ...]) for every list of records in a JSON document."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield from _record_lists(value, f"{path}.{key}")
    elif isinstance(data, list):
        records = [item for item in data if isinstance(item, dict)]
        if records:
            yield path, records
            for item in records[:1]:
                # nested record lists are compared through their parent's path
                for key, value in item.items():
                    if isinstance(value, (dict, list)):
                        yield from _record_lists(value, f"{path}[].{key}")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def mirrored_records(template, real, tolerance: float = 0.10, minimum: int = 6,
                     share: float = 0.6) -> list[dict]:
    """Record lists of ``template`` whose numbers track ``real`` position by
    position: at least ``minimum`` numeric fields compared and ``share`` of
    them within ``tolerance`` of the same field of the same-numbered real
    record. Flags (0 / 1) are not counted. An invented list matches a real one
    on a field here and there; a rounded copy matches on nearly all of them."""
    real_lists = dict(_record_lists(real))
    out = []
    for path, records in _record_lists(template):
        theirs = real_lists.get(path) or []
        compared = close = 0
        for mine, other in zip(records, theirs):
            for key, value in mine.items():
                if not _is_number(value) or value in (0, 1) or not _is_number(other.get(key)):
                    continue
                compared += 1
                actual = other[key]
                if value == actual or (actual and abs(value - actual) <= tolerance * abs(actual)):
                    close += 1
        if compared >= minimum and close >= share * compared:
            out.append({"list": path.lstrip("."), "compared": compared, "close": close})
    return out


def template_pairs() -> list[tuple[Path, Path]]:
    """(tracked template, the tenant's own file) for every tracked JSON config
    that has a counterpart in config/local."""
    pairs = []
    for path in sorted((ROOT / "config").glob("*.json")) + sorted((ROOT / "config" / "examples").glob("*.json")):
        mine = LOCAL / path.name
        if mine.is_file():
            pairs.append((path, mine))
    for path in sorted((ROOT / "modules").glob("*/*.json")):
        mine = LOCAL / "modules" / path.parent.name / path.name.replace(".example", "")
        if mine.is_file():
            pairs.append((path, mine))
    return pairs
