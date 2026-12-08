"""Whitespace-seeded env credentials must read as ABSENT in the adapters.

Third member of the whitespace-backstop family (after `_load_creds` and
`local_overlay._read_cloud_secret`), found 2026-08-16 while chasing the Tesla
"auth failed / 412" report. deploy.py seeds every never-uploaded secret with a
whitespace-only version so Cloud Run can resolve the ref, and documents the
contract: "Consumers strip." The monitoring adapters read those secrets as env
vars and did not strip — `"\n"` is truthy, so a deployment with NO Tesla
credentials presented as one with BAD Tesla credentials:

  * local (var unset):        `_has_credentials()` False → honest
                              "credentials not configured" warning
  * cloud (var = "\n"):       truthy → adapter attempts auth with garbage →
                              "Tesla auth failed or no energy products (412)"

Same defect, two different stories — the divergence itself cost diagnosis time.
"""
from __future__ import annotations

import pytest

_ADAPTERS = [
    ("tesla", "core.providers.monitoring.tesla", "TeslaProvider",
     ["TESLA_ACCESS_TOKEN", "TESLA_REFRESH_TOKEN", "TESLA_CLIENT_ID",
      "TESLA_CLIENT_SECRET", "TESLA_ENERGY_SITE_ID"]),
    ("enphase", "core.providers.monitoring.enphase", "EnphaseAdapter",
     ["ENPHASE_API_KEY", "ENPHASE_CLIENT_ID", "ENPHASE_CLIENT_SECRET",
      "ENPHASE_REFRESH_TOKEN", "ENPHASE_SYSTEM_ID"]),
]


def _build(module_name: str, cls_name: str, monkeypatch, tmp_path):
    # Isolate from the real overlay/seed so only env is under test.
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    from core.providers.monitoring import local_overlay
    monkeypatch.setattr(local_overlay, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.delenv("SECRET_MONITORING_TOKENS", raising=False)
    import importlib
    mod = importlib.import_module(module_name)
    return getattr(mod, cls_name)()


@pytest.mark.parametrize("name,module_name,cls_name,env_vars", _ADAPTERS)
def test_whitespace_env_reads_as_not_configured(name, module_name, cls_name,
                                                env_vars, monkeypatch, tmp_path):
    """The cloud's backstop values must produce the same honest state as a
    bare local environment."""
    for v in env_vars:
        monkeypatch.setenv(v, "\n")
    adapter = _build(module_name, cls_name, monkeypatch, tmp_path)
    assert not adapter._has_credentials(), (
        f"{name}: whitespace-only env vars were treated as real credentials — "
        "the deployment-with-no-secret then reports auth FAILURE instead of "
        "'credentials not configured'"
    )


@pytest.mark.parametrize("name,module_name,cls_name,env_vars", _ADAPTERS)
def test_real_env_values_still_count(name, module_name, cls_name, env_vars,
                                     monkeypatch, tmp_path):
    """Guard against over-stripping: genuine values must still register."""
    for v in env_vars:
        monkeypatch.setenv(v, "real-value")
    adapter = _build(module_name, cls_name, monkeypatch, tmp_path)
    assert adapter._has_credentials(), f"{name}: real env values were dropped"
