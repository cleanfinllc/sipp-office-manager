"""Client credentials (id/secret/api-key) are storable in the token store.

Requested 2026-08-16 after the Tesla hunt: TESLA_CLIENT_ID/SECRET existed
nowhere — not in env, not in config, and the cloud value-secrets were
whitespace backstops (F-7). Rather than adding four more env-sourced secrets
that can silently sit unset, the client credentials live in the provider
sections of the monitoring token store, which already has the full
distribution story: seed file -> cloud secret (SECRET_MONITORING_TOKENS) ->
writable store, merged by ``load_section``. Cloud jobs pick them up through the
existing secret with no rebuild.

Precedence: explicit kwarg > env var > store section. Client credentials do
not rotate, so unlike refresh tokens the store only FILLS BLANKS — an operator
exporting a corrected TESLA_CLIENT_ID must win over a stale stored one.

``scripts/seed_monitoring_credentials.py`` reads the *_CLIENT_ID/... env vars
(.env.local auto-loaded) and writes them into the seed file and writable store.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def stores(monkeypatch, tmp_path):
    from core.providers.monitoring import local_overlay
    seed = tmp_path / "seed.json"
    store = tmp_path / "store.json"
    monkeypatch.setattr(local_overlay, "SEED_FILE", seed)
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(store))
    monkeypatch.delenv("SECRET_MONITORING_TOKENS", raising=False)
    for v in ("TESLA_ACCESS_TOKEN", "TESLA_REFRESH_TOKEN", "TESLA_CLIENT_ID",
              "TESLA_CLIENT_SECRET", "TESLA_ENERGY_SITE_ID",
              "ENPHASE_API_KEY", "ENPHASE_CLIENT_ID", "ENPHASE_CLIENT_SECRET",
              "ENPHASE_REFRESH_TOKEN", "ENPHASE_SYSTEM_ID"):
        monkeypatch.delenv(v, raising=False)
    return seed, store


def test_tesla_reads_client_credentials_from_the_store(stores):
    seed, _ = stores
    seed.write_text(json.dumps({"tesla": {
        "client_id": "cid-from-store", "client_secret": "sec-from-store",
        "refresh_token": "rt"}}))
    from core.providers.monitoring.tesla import TeslaProvider
    p = TeslaProvider()
    assert p._client_id == "cid-from-store"
    assert p._client_secret == "sec-from-store"
    assert p._has_credentials()


def test_enphase_reads_client_credentials_from_the_store(stores):
    seed, _ = stores
    seed.write_text(json.dumps({"enphase": {
        "api_key": "key-from-store", "client_id": "cid",
        "client_secret": "sec", "refresh_token": "rt"}}))
    from core.providers.monitoring.enphase import EnphaseAdapter
    p = EnphaseAdapter()
    assert p._api_key == "key-from-store"
    assert p._has_credentials()


def test_env_wins_over_the_store_for_client_credentials(stores, monkeypatch):
    """Client creds do not rotate — a deliberate operator export must win."""
    seed, _ = stores
    seed.write_text(json.dumps({"tesla": {"client_id": "stale-stored"}}))
    monkeypatch.setenv("TESLA_CLIENT_ID", "fresh-from-env")
    from core.providers.monitoring.tesla import TeslaProvider
    assert TeslaProvider()._client_id == "fresh-from-env"


def test_rotating_tokens_keep_store_over_env_precedence(stores, monkeypatch):
    """The opposite rule for refresh tokens must survive this change: env is a
    one-time seed and the stored rotation wins."""
    seed, _ = stores
    seed.write_text(json.dumps({"tesla": {"refresh_token": "rotated-live"}}))
    monkeypatch.setenv("TESLA_REFRESH_TOKEN", "stale-env-seed")
    from core.providers.monitoring.tesla import TeslaProvider
    assert TeslaProvider()._refresh_token == "rotated-live"


def test_seeder_writes_env_values_into_the_config_file(stores, monkeypatch):
    seed, store = stores
    monkeypatch.setenv("TESLA_CLIENT_ID", "cid-env")
    monkeypatch.setenv("TESLA_CLIENT_SECRET", "sec-env")
    monkeypatch.setenv("ENPHASE_API_KEY", "key-env")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "seed_monitoring_credentials",
        ROOT / "scripts" / "seed_monitoring_credentials.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    written = mod.seed_from_env()
    assert "tesla" in written and "enphase" in written
    for path in (seed, store):
        data = json.loads(path.read_text())
        assert data["tesla"]["client_id"] == "cid-env"
        assert data["tesla"]["client_secret"] == "sec-env"
        assert data["enphase"]["api_key"] == "key-env"


def test_seeder_never_writes_empty_or_whitespace_values(stores, monkeypatch):
    seed, store = stores
    monkeypatch.setenv("TESLA_CLIENT_ID", "\n")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "seed_monitoring_credentials",
        ROOT / "scripts" / "seed_monitoring_credentials.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    written = mod.seed_from_env()
    assert "tesla" not in written
    if seed.exists():
        assert "client_id" not in json.loads(seed.read_text()).get("tesla", {})
