"""
folder_registry.py — one filing folder per vendor (ap_db.vendor_folder_registry).

Step 4 used to ask Gemini for a destination folder per invoice, looking at that
invoice alone. Nothing compared the answers, so one insurer's seven per-LLC
bills landed in five folders — two of them named after our own LLCs, because
the LLC name is the most prominent thing on a per-project bill.

The registry is the comparison. Once a vendor has a folder, every later bill of
that vendor is filed there in code, with no model call:

  * ``proposed``  — recorded by the first filing of a new vendor, or seeded by
    the weekly audit from a vendor whose filed history already agrees. It
    routes, so the second bill follows the first.
  * ``confirmed`` — a person approved it (an audit finding, or an explicit
    choice). Only a confirmed entry may REPLACE an existing one.

The key is ``_common.normalize_vendor_key`` — the same key the deterministic
folder match uses — so "Acme Pest Control, Inc." and "Acme Pest Control" share
an entry.
"""

from __future__ import annotations

from _common import (
    REVIEW_FOLDER, TRASH_FOLDER, UNMATCHED_FOLDER, UNROUTED_FOLDER,
    normalize_vendor_key, validate_vendor_name,
)

#: O&M bills are filed per SITE ("OM - <site> - <vendor>") because the O&M
#: cost scan (om-manager fetch-new-invoices.py) takes the project from that
#: folder name. A multi-site vendor has several such folders, so one registry
#: folder would pile every site's bills into one site. They stay out.
OM_PREFIX = "OM - "


def is_site_folder(folder: str | None) -> bool:
    """True for "OM - <site> - <vendor>" (the scan's per-site form, including
    its " -DG " dash variant); "OM - <vendor>" is an ordinary vendor folder."""
    import re
    name = str(folder or "")
    if not name.startswith(OM_PREFIX):
        return False
    rest = re.sub(r"\s+-([A-Z])", r" - \1", name[len(OM_PREFIX):])
    return " - " in rest

#: Folders a vendor may never be registered to.
CONTROL_FOLDERS = {REVIEW_FOLDER, TRASH_FOLDER, UNMATCHED_FOLDER, UNROUTED_FOLDER, "Inbox"}


def _row(r) -> dict:
    return dict(r) if r is not None else {}


def load_registry(conn) -> dict[str, dict]:
    """vendor_key -> {folder, status, vendor_name} for every entry."""
    rows = conn.execute(
        "SELECT vendor_key, vendor_name, folder, status FROM vendor_folder_registry"
    ).fetchall()
    return {r["vendor_key"]: _row(r) for r in rows}


def lookup(registry: dict[str, dict], vendor_name: str | None) -> dict | None:
    """The registry entry for a vendor name, or None (never a per-site folder)."""
    key = normalize_vendor_key(vendor_name or "")
    entry = registry.get(key) if key else None
    if entry and is_site_folder(entry.get("folder")):
        return None
    return entry


def registrable(vendor_name: str | None, folder: str | None) -> bool:
    """True when (vendor, folder) is a pair worth recording."""
    if not folder or folder in CONTROL_FOLDERS or folder.startswith("_"):
        return False
    if is_site_folder(folder):
        return False
    if not normalize_vendor_key(vendor_name or ""):
        return False
    return bool(validate_vendor_name(vendor_name))


def record(conn, vendor_name: str, folder: str, *, status: str = "proposed",
           source: str = "filing", decided_by: str | None = None) -> bool:
    """Record vendor -> folder. Returns True if the registry changed.

    A ``proposed`` record never overwrites an existing entry (first filing
    wins until a person decides). A ``confirmed`` record replaces whatever is
    there. Does NOT commit: the caller owns the transaction.
    """
    if status not in ("proposed", "confirmed"):
        raise ValueError(f"unknown registry status {status!r}")
    if not registrable(vendor_name, folder):
        return False
    key = normalize_vendor_key(vendor_name)
    if status == "confirmed":
        cur = conn.execute(
            "INSERT INTO vendor_folder_registry "
            "  (vendor_key, vendor_name, folder, status, source, decided_by) "
            "VALUES (?, ?, ?, 'confirmed', ?, ?) "
            "ON CONFLICT (vendor_key) DO UPDATE SET folder = EXCLUDED.folder, "
            "  vendor_name = EXCLUDED.vendor_name, status = 'confirmed', "
            "  source = EXCLUDED.source, decided_by = EXCLUDED.decided_by, "
            "  updated_at = NOW()",
            (key, vendor_name.strip(), folder, source, decided_by),
        )
    else:
        cur = conn.execute(
            "INSERT INTO vendor_folder_registry "
            "  (vendor_key, vendor_name, folder, status, source) "
            "VALUES (?, ?, ?, 'proposed', ?) "
            "ON CONFLICT (vendor_key) DO NOTHING",
            (key, vendor_name.strip(), folder, source),
        )
    return bool(getattr(cur, "rowcount", 1))


def forget(conn, vendor_key: str) -> None:
    """Drop a PROPOSED entry (a person rejected it). A confirmed one stays."""
    conn.execute(
        "DELETE FROM vendor_folder_registry WHERE vendor_key = ? AND status = 'proposed'",
        (vendor_key,),
    )
