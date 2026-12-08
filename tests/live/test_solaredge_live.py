"""SolarEdge live validation — per-site keys, read-only.

SolarEdge issues ONE API KEY PER SITE. Keys are discovered from
``SOLAREDGE_API_KEY_<siteId>`` env vars (.env.local) and each key is
validated against the site its NAME claims — a key that answers for a
different site is a mis-filed credential that would silently serve another
site's data, so it must fail here by name. The legacy account-wide
``SOLAREDGE_API_KEY`` still runs the same checks against whatever sites it
serves.

Runs whenever ≥1 key is present (tests/capabilities.py — never an opt-in
flag). Every call is a GET, charged against the 300/day/site budget through
the same budgeter production uses.

The telemetry test is the CAPABILITY RATCHET: the moment real electricals
come back live, INVERTER_TELEMETRY must be declared on the adapter — and
until they do, it must not be.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from tests.capabilities import solaredge_reason, solaredge_site_keys

_reason = solaredge_reason()
pytestmark = pytest.mark.skipif(bool(_reason), reason=_reason)


def _key_site_pairs() -> list[tuple[str, str]]:
    """[(claimed_site_id, api_key)] — '' site id for the legacy single key."""
    import os
    pairs = [(sid, key) for sid, key in sorted(solaredge_site_keys().items())]
    legacy = os.environ.get("SOLAREDGE_API_KEY", "")
    if legacy and not pairs:
        pairs.append(("", legacy))
    return pairs


def _adapter(api_key: str):
    from core.providers.monitoring.solaredge import SolarEdgeAdapter
    return SolarEdgeAdapter(api_key=api_key)


# Test ids carry the SITE only. The key is a credential; as a parametrize
# value it was printed in every test id of every run (2026-11-30).
_PAIRS = _key_site_pairs() or [("none", "")]
_PAIR_IDS = [site for site, _ in _PAIRS]


@pytest.mark.parametrize("claimed_site,key", _PAIRS, ids=_PAIR_IDS)
def test_key_serves_the_site_its_name_claims(claimed_site, key):
    """SOLAREDGE_API_KEY_<siteId>'s key must answer for site <siteId> —
    a mismatched key silently serves ANOTHER site's data downstream."""
    if not key:
        pytest.skip("no keys discovered")
    sites = _adapter(key).list_sites()
    assert sites, f"key for site {claimed_site!r} returned no sites"
    served = {s["site_id"] for s in sites}
    if claimed_site:
        assert claimed_site in served, (
            f"key named for site {claimed_site} actually serves {served} — "
            "mis-filed credential; fix the env var name or the key")


@pytest.mark.parametrize("claimed_site,key", _PAIRS, ids=_PAIR_IDS)
def test_energy_daily_per_site(claimed_site, key):
    if not key:
        pytest.skip("no keys discovered")
    from datetime import date
    a = _adapter(key)
    site_id = claimed_site or a.list_sites()[0]["site_id"]
    end = date.today() - timedelta(days=1)
    rows = a.get_energy_production(site_id, end - timedelta(days=6), end)
    assert rows, f"no energy rows for site {site_id}"
    assert any(r["energy_kwh"] is not None for r in rows)


@pytest.mark.parametrize("claimed_site,key", _PAIRS, ids=_PAIR_IDS)
def test_devices_discoverable(claimed_site, key):
    if not key:
        pytest.skip("no keys discovered")
    a = _adapter(key)
    site_id = claimed_site or a.list_sites()[0]["site_id"]
    devices = a.discover_devices(site_id)
    assert devices, f"equipment list empty for site {site_id}"
    assert all(d["external_device_id"] for d in devices)


def test_inverter_telemetry_is_real_and_capability_ratchets():
    """Real electricals must come back non-None — and once they do, the
    adapter MUST declare INVERTER_TELEMETRY (and not before)."""
    pairs = _key_site_pairs()
    if not pairs or not pairs[0][1]:
        pytest.skip("no keys discovered")
    from core.providers.monitoring.capabilities import Capability
    claimed_site, key = pairs[0]
    a = _adapter(key)
    site_id = claimed_site or a.list_sites()[0]["site_id"]
    end = datetime.now().replace(hour=23, minute=59, second=0, microsecond=0) \
        - timedelta(days=1)
    rows = a.get_inverter_data(site_id, end - timedelta(days=1), end)
    assert rows, f"no telemetry rows for site {site_id} — communicating?"
    powered = [r for r in rows if r["power_kw"] is not None]
    volted = [r for r in rows if r["voltage_v"] is not None]
    assert powered or volted, (
        "every electrical field came back None — the endpoint is not "
        "serving real telemetry; do NOT declare INVERTER_TELEMETRY")
    assert Capability.INVERTER_TELEMETRY in a.capabilities, (
        "live telemetry works — declare Capability.INVERTER_TELEMETRY on "
        "SolarEdgeAdapter (this suite has now demonstrated it)")


def test_requests_were_budgeted():
    """The suite's own calls must appear in the shared ledger — proving the
    budgeter sits in the request path, not decoration."""
    pairs = _key_site_pairs()
    if not pairs or not pairs[0][1]:
        pytest.skip("no keys discovered")
    from core.providers.monitoring.budget import spent
    claimed_site, key = pairs[0]
    site_id = claimed_site or _adapter(key).list_sites()[0]["site_id"]
    assert spent("solaredge", str(site_id)) > 0
