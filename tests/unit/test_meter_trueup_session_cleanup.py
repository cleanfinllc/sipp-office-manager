"""meter_trueup must close its AlsoEnergy aiohttp session.

Found live 2026-08-17 (loop-2 finding F-3, findings/20260817T005443Z.jsonl): a
GUI-launched meter_trueup run (rc=0, 8/8 sites, 0.0% invoice variance) exited
with ``Unclosed client session`` / ``Unclosed connector``. 
``fetch_meter_readings.py`` creates an ``AlsoEnergyDriver`` whose lazy
``_session()`` builds a persistent aiohttp ``ClientSession`` on the monitoring
bridge loop; ``AlsoEnergyDriver.close()`` existed but the caller never invoked
it, so the connection pool was torn down only by GC at process exit.

The leak is a caller-side lifecycle bug (the driver's own ``close()`` is
correct), so the guards here pin (a) that ``fetch_and_trueup`` closes the
driver and (b) that the close is guaranteed by a ``finally`` block, plus
(c) that ``AlsoEnergyDriver.close()`` actually tears the session down.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FETCH = ROOT / "modules/meter-trueup/scripts/fetch_meter_readings.py"


def test_fetch_and_trueup_closes_the_driver_session():
    """The caller owns the driver's lifetime; without a close() the persistent
    aiohttp session leaks and the process exits with a ResourceWarning."""
    src = FETCH.read_text(encoding="utf-8")
    assert "driver.close()" in src, (
        "fetch_and_trueup never closes the AlsoEnergyDriver — the persistent "
        "aiohttp session leaks (Unclosed client session/connector at exit)")


def test_close_is_guaranteed_by_a_finally_block():
    """A bare close at the end of the happy path would not run when an
    exception propagates mid-fetch; the close must sit in a finally."""
    src = FETCH.read_text(encoding="utf-8")
    m = re.search(r"finally:\n(?:.*\n){0,6}?(\s*driver\.close\(\))", src)
    assert m, "driver.close() is not reached from a finally block"


def test_driver_close_tears_down_the_aiohttp_session():
    """The driver's close() must actually close the session/connector — pinning
    the existing behavior so the caller-side fix above has something real to
    call."""
    from core.providers.monitoring.alsoenergy import AlsoEnergyDriver

    d = AlsoEnergyDriver()
    sess = d._session()
    assert sess is not None and not sess.closed
    d.close()
    assert d._sess is None or d._sess.closed
