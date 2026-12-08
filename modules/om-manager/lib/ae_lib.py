"""Compatibility shim — the AlsoEnergy client moved to
``core/providers/monitoring/alsoenergy_client.py``.

Module ALIASING, not ``import *``: ae_lib has no ``__all__``, consumers reach
underscore names (``_ensure_valid_token``), and
``refresh_site_names`` rebinds ``SITE_NAMES`` via ``globals()`` — a
star-import copies bindings and would serve stale values and lose the
underscore surface. Aliasing makes this module BE the client module, so
attribute access, rebinds, and test monkeypatching all keep working.

This shim dies when the last ``lib.ae_lib`` / ``import ae_lib`` consumer
moves onto the driver (plan PR8).

NOTE for containers: the client now lives in baked ``core/``, while this
shim is in bind-mounted ``modules/``. A stale image raises ImportError here —
which consumers must NOT swallow into a silent degradation path; rebuild the
dashboard AND scheduler images (both bake core/).
"""
import sys

import core.providers.monitoring.alsoenergy_client as _client

sys.modules[__name__] = _client
