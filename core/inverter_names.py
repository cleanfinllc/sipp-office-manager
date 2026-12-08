"""AlsoEnergy inverter-name normalisation — one definition.

AE reports a device under several names. The alerts feed gives the measurement
point (``SMA CORE-1 62kW - Inv 2 capacity (DC)``); ``inverter_registry`` stores
the device (``SMA CORE-1 62kW - Inv 2``). Comparing them needs the same
normalisation on both sides, and `scripts/report_ticket_identity.py` has to use
exactly the normaliser the ingest uses or it reports disagreements that are only
its own.

Lifted out of ``modules/om-manager/scripts/1-parse-alsoEnergy.py`` (which now
imports it) rather than copied — a rule written twice is how three ``om_db``
tables ended up in the wrong schema file.
"""
from __future__ import annotations

import re

_RE_INV_KW       = re.compile(r"\s+\d+(?:\.\d+)?\s*kwp?\s*$", re.IGNORECASE)
_RE_INV_PAREN    = re.compile(r"\s*\([^)]+\)\s*$")
_RE_INV_CAPACITY = re.compile(r"\s+capacity\s*$", re.IGNORECASE)


def normalize_inverter_name(name: str) -> str:
    """Strip a trailing kW suffix, a parenthetical serial and the 'capacity'
    keyword; collapse whitespace; lowercase.

    Note what it deliberately does NOT strip: the trailing unit number.
    ``- Inv 1`` and ``- Inv 2`` normalise to different strings, because that
    digit is the entire identity of the device.
    """
    name = _RE_INV_PAREN.sub("", name or "")
    name = _RE_INV_CAPACITY.sub("", name)
    name = _RE_INV_KW.sub("", name)
    return " ".join(name.split()).lower()
