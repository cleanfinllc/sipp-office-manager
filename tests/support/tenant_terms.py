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
