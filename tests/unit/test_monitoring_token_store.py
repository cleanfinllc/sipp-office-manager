"""Unit tests for the monitoring provider token store.

Enphase and Tesla rotate their refresh token on every use, so persistence is a
correctness requirement. Two defects this pins:

  * Preferring ``*_REFRESH_TOKEN`` env vars over the persisted value replayed a
    one-time seed forever — Enphase returned 401 invalid_token on every run
    while a working token sat in the overlay.
  * Tesla kept rotated tokens in memory only, so each process replayed the
    original env token until it died with ``login_required``.
"""
from __future__ import annotations

import json

import pytest

from core.providers.monitoring import local_overlay as store


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    """Point both the seed and the writable store at temp files."""
    monkeypatch.setattr(store, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    return tmp_path


def _write(path, payload):
    path.write_text(json.dumps(payload))


def test_missing_files_yield_empty(_isolated_store):
    assert store.load_section("enphase") == {}


def test_seed_is_used_when_store_absent(_isolated_store):
    _write(store.SEED_FILE, {"enphase": {"refresh_token": "seed-token"}})
    assert store.load_section("enphase")["refresh_token"] == "seed-token"


def test_store_wins_over_seed(_isolated_store):
    """The rotated value must beat the checked-in seed."""
    _write(store.SEED_FILE, {"enphase": {"refresh_token": "stale-seed"}})
    _write(store.store_path(), {"enphase": {"refresh_token": "rotated"}})
    assert store.load_section("enphase")["refresh_token"] == "rotated"


def test_seed_keys_survive_partial_store(_isolated_store):
    """A store holding only a token keeps other seed fields (e.g. system id)."""
    _write(store.SEED_FILE, {"enphase": {"refresh_token": "s", "system_id": "42"}})
    _write(store.store_path(), {"enphase": {"refresh_token": "rotated"}})
    merged = store.load_section("enphase")
    assert merged == {"refresh_token": "rotated", "system_id": "42"}


def test_sections_are_independent(_isolated_store):
    store.save_section("enphase", {"refresh_token": "e1"})
    store.save_section("tesla", {"refresh_token": "t1"})
    assert store.load_section("enphase")["refresh_token"] == "e1"
    assert store.load_section("tesla")["refresh_token"] == "t1"


def test_save_merges_into_existing_section(_isolated_store):
    store.save_section("tesla", {"refresh_token": "t1", "access_token": "a1"})
    store.save_section("tesla", {"access_token": "a2"})
    section = store.load_section("tesla")
    assert section["refresh_token"] == "t1"
    assert section["access_token"] == "a2"


def test_reset_replaces_rather_than_merges(_isolated_store):
    """Re-auth must not leave a stale access token behind."""
    store.save_section("tesla", {"refresh_token": "old", "access_token": "stale",
                                 "token_expiry": 999})
    store.reset_section("tesla", {"refresh_token": "brand-new"})
    assert store.load_section("tesla") == {"refresh_token": "brand-new"}


def test_save_reports_failure_when_unwritable(_isolated_store, monkeypatch):
    """A silent failure here means the next run replays a dead token."""
    monkeypatch.setenv("MONITORING_TOKEN_STORE", "/proc/nope/tokens.json")
    assert store.save_section("tesla", {"refresh_token": "x"}) is False


def test_corrupt_store_does_not_raise(_isolated_store):
    store.store_path().write_text("{not json")
    _write(store.SEED_FILE, {"enphase": {"refresh_token": "seed"}})
    assert store.load_section("enphase")["refresh_token"] == "seed"


def test_default_store_is_writable_location(monkeypatch):
    """credentials/ is bind-mounted read-write in Docker; config/ is :ro."""
    monkeypatch.delenv("MONITORING_TOKEN_STORE", raising=False)
    assert store.store_path().parent.name == "credentials"


def test_env_override_is_honoured(_isolated_store, tmp_path, monkeypatch):
    target = tmp_path / "custom" / "tokens.json"
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(target))
    assert store.save_section("enphase", {"refresh_token": "v"}) is True
    assert target.exists()


# ── Two writers, one secret: a save must never drop another provider ─────────
#
# On Cloud Run the writable file is ephemeral and empty at container start, so
# a payload built from the file alone overwrote the whole secret with one
# section. Measured 2026-10-20: monitoring-tokens v210-v216 held only
# alsoenergy, v218 only enphase.

def _cloud(monkeypatch, secret: dict | None):
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    monkeypatch.setenv("PROJECT_ID", "p")
    if secret is None:
        monkeypatch.delenv("SECRET_MONITORING_TOKENS", raising=False)
    else:
        monkeypatch.setenv("SECRET_MONITORING_TOKENS", json.dumps(secret))
    written: list = []
    monkeypatch.setattr(store, "_write_token_to_secret_manager",
                        lambda name, payload: written.append((name, json.loads(payload))))
    return written


def test_a_cloud_save_keeps_the_other_providers_sections(_isolated_store, monkeypatch):
    written = _cloud(monkeypatch, {"alsoenergy": {"access_token": "ae", "expires_at": 1}})
    assert not store.store_path().exists(), "fresh container: no writable file yet"
    store.save_section("enphase", {"refresh_token": "e-new"})
    assert len(written) == 1
    name, payload = written[0]
    assert name == store.CLOUD_SECRET_NAME
    assert payload == {"alsoenergy": {"access_token": "ae", "expires_at": 1},
                       "enphase": {"refresh_token": "e-new"}}, payload
    assert json.loads(store.store_path().read_text()) == payload


def test_a_cloud_save_prefers_this_executions_rotation_over_the_secret_snapshot(
        _isolated_store, monkeypatch):
    """The file holds what THIS execution rotated; the env snapshot is older."""
    written = _cloud(monkeypatch, {"enphase": {"refresh_token": "snapshot"},
                                   "alsoenergy": {"access_token": "ae"}})
    _write(store.store_path(), {"enphase": {"refresh_token": "rotated-earlier-this-run"}})
    store.save_section("tesla", {"refresh_token": "t"})
    payload = written[0][1]
    assert payload["enphase"]["refresh_token"] == "rotated-earlier-this-run"
    assert payload["alsoenergy"] == {"access_token": "ae"}
    assert payload["tesla"] == {"refresh_token": "t"}


def test_the_seed_file_is_ignored_on_a_cloud_runtime(_isolated_store, monkeypatch):
    """A seed file baked into an image carries whatever token the workstation
    held at build time — rotated away by the time the image runs. Cloud seeds
    are the Secret-Manager-backed env vars, never a file from the build context."""
    _write(store.SEED_FILE, {"enphase": {"refresh_token": "stale-baked-into-image"}})
    _cloud(monkeypatch, None)
    assert store.load_section("enphase") == {}
    monkeypatch.delenv("CLOUD_RUN_JOB")
    assert store.load_section("enphase")["refresh_token"] == "stale-baked-into-image"


def test_dockerignore_keeps_the_seed_file_out_of_images():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    patterns = [l.strip() for l in (root / ".dockerignore").read_text().splitlines()
                if l.strip() and not l.startswith("#")]
    # The autouse fixture repoints SEED_FILE at tmp_path, so read the real
    # default from the module source rather than the patched attribute.
    import re
    src = (root / "core" / "providers" / "monitoring" / "local_overlay.py").read_text()
    m = re.search(r'SEED_FILE = REPO_ROOT / "([^"]+)" / "([^"]+)"', src)
    assert m, "SEED_FILE definition not found"
    rel = f"{m.group(1)}/{m.group(2)}"
    assert rel in patterns, f"{rel} must be excluded from the build context"


# ── Enphase: the persisted access token must carry a real expiry ─────────────

def test_enphase_persists_the_access_token_expiry(_isolated_store, monkeypatch):
    """token_expiry was assigned AFTER _save_overlay(), so every persisted
    access token carried 0.0 and the next run discarded it and burned a
    rotation re-fetching one (monitoring-tokens v218, 2026-10-20)."""
    import io
    import time
    from core.providers.monitoring import enphase as mod

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(mod, "urlopen", lambda req, timeout=15: _Resp(json.dumps(
        {"access_token": "acc", "refresh_token": "rot", "expires_in": 86400}).encode()))
    p = mod.EnphaseAdapter(api_key="k", client_id="c", client_secret="s", refresh_token="r0")
    assert p._maybe_refresh() is True
    saved = json.loads(store.store_path().read_text())["enphase"]
    assert saved["refresh_token"] == "rot"
    assert saved["access_token"] == "acc"
    assert saved["token_expiry"] > time.time() + 80000, saved
