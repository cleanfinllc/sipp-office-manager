"""AE token broker — single auth path, single-flight, None semantics.

AlsoEnergy revokes prior tokens on a new password login, so independent
password grants make consumers invalidate each other's tokens. Three guards:

1. The auth endpoint path literal appears ONLY in the AE client (ae_lib /
   alsoenergy_client) — no other module may mint its own token.
2. The broker serializes concurrent token acquisition (single-flight).
3. ae_analyst's production summarizer treats a missing bin as UNKNOWN
   (None), never 0.0 — a zero reading classifies an inverter as dead.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from tests.support.aio import run_coro

REPO_ROOT = Path(__file__).resolve().parents[2]

# Files allowed to carry the AE auth endpoint path literal: the client that
# owns the request (pre-move and post-move locations) — nothing else.
_AUTH_LITERAL = "Auth/" + "token"   # split so this file passes its own scan
_ALLOWED = {
    REPO_ROOT / "modules" / "om-manager" / "lib" / "ae_lib.py",
    REPO_ROOT / "core" / "providers" / "monitoring" / "alsoenergy_client.py",
}


def test_auth_endpoint_literal_only_in_ae_client():
    """No module besides the AE client may reference the auth endpoint —
    an inline password grant anywhere else revokes the shared token."""
    offenders = []
    for py in REPO_ROOT.rglob("*.py"):
        if "__pycache__" in py.parts or ".git" in py.parts:
            continue
        if py in _ALLOWED or py.name == Path(__file__).name:
            continue
        try:
            text = py.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        if _AUTH_LITERAL in text:
            offenders.append(str(py.relative_to(REPO_ROOT)))
    assert not offenders, (
        f"AE auth endpoint referenced outside the client: {offenders} — "
        "obtain tokens via core.providers.monitoring.token_broker.get_ae_token"
    )


# ── Credential loading ──────────────────────────────────────────────────────

def test_env_credentials_win(monkeypatch):
    from core.providers.monitoring import token_broker as tb
    monkeypatch.setenv("AE_USERNAME", "env-user")
    monkeypatch.setenv("AE_PASSWORD", "env-pass")
    assert tb.load_ae_credentials() == ("env-user", "env-pass")


def test_file_credentials_fallback(monkeypatch, tmp_path):
    from core.providers.monitoring import token_broker as tb
    monkeypatch.delenv("AE_USERNAME", raising=False)
    monkeypatch.delenv("AE_PASSWORD", raising=False)
    creds = tmp_path / "ae-credentials.json"
    creds.write_text(json.dumps({"username": "file-user", "password": "file-pass"}))
    monkeypatch.setattr(tb, "_AE_CREDS_FILE", creds)
    assert tb.load_ae_credentials() == ("file-user", "file-pass")


def test_missing_credentials_is_named_failure(monkeypatch, tmp_path):
    """A missing credential must raise with the remedy named — never proceed
    to an empty-string login."""
    from core.providers.monitoring import token_broker as tb
    monkeypatch.delenv("AE_USERNAME", raising=False)
    monkeypatch.delenv("AE_PASSWORD", raising=False)
    monkeypatch.setattr(tb, "_AE_CREDS_FILE", tmp_path / "absent.json")
    with pytest.raises(RuntimeError, match="AE_USERNAME"):
        tb.load_ae_credentials()


# ── Single-flight ───────────────────────────────────────────────────────────

def _fake_ae_lib(concurrency_box: dict):
    """A stand-in ae_lib whose get_token_sync records concurrent entries."""
    mod = types.ModuleType("ae_lib")
    lock = threading.Lock()

    def get_token_sync(username, password, token=None):
        with lock:
            concurrency_box["current"] += 1
            concurrency_box["max"] = max(concurrency_box["max"],
                                         concurrency_box["current"])
        time.sleep(0.05)
        with lock:
            concurrency_box["current"] -= 1
        return "tok-" + username

    mod.get_token_sync = get_token_sync
    return mod


def test_concurrent_token_calls_serialize(monkeypatch, tmp_path):
    """Two threads asking for a token must never both be inside the
    validate-or-grant sequence — that is how two password grants happen and
    revoke each other."""
    from core.providers.monitoring import token_broker as tb
    box = {"current": 0, "max": 0}
    monkeypatch.setitem(sys.modules, "ae_lib", _fake_ae_lib(box))
    monkeypatch.setattr(tb, "_LOCK_FILE", tmp_path / "cache.lock")
    monkeypatch.setenv("AE_USERNAME", "u")
    monkeypatch.setenv("AE_PASSWORD", "p")

    results = []
    threads = [threading.Thread(target=lambda: results.append(tb.get_ae_token()))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == ["tok-u"] * 4
    assert box["max"] == 1, f"token acquisition ran {box['max']}-wide; must serialize"


def test_broker_works_inside_running_loop(monkeypatch, tmp_path):
    """query_ae_production may be invoked from a thread that carries a
    running event loop; the broker must not die on asyncio.run."""
    from core.providers.monitoring import token_broker as tb
    box = {"current": 0, "max": 0}
    monkeypatch.setitem(sys.modules, "ae_lib", _fake_ae_lib(box))
    monkeypatch.setattr(tb, "_LOCK_FILE", tmp_path / "cache.lock")
    monkeypatch.setenv("AE_USERNAME", "u")
    monkeypatch.setenv("AE_PASSWORD", "p")

    async def _inside_loop():
        return tb.get_ae_token()

    assert run_coro(_inside_loop()) == "tok-u"


# ── ae_analyst None semantics ───────────────────────────────────────────────

def _mk_inverters():
    return [
        {"hardwareId": 1, "name": "Inv 1", "ratedKw": 62.0},
        {"hardwareId": 2, "name": "Inv 2", "ratedKw": 62.0},
        {"hardwareId": 3, "name": "Inv 3", "ratedKw": 62.0},
    ]


def test_unknown_days_are_none_not_zero():
    """A None day is excluded from the average — it must not drag a healthy
    inverter toward zero (0.0 = dead = ticket; None = unknown)."""
    from core.ae_analyst import summarize_ae_production
    out = summarize_ae_production(_mk_inverters(), {
        1: [100.0, None, 100.0],   # one unknown day
        2: [100.0, 100.0, 100.0],
        3: [100.0, 100.0, 100.0],
    })
    by_name = {r["name"]: r for r in out["inverters"]}
    assert by_name["Inv 1"]["avg_kwh"] == 100.0, \
        "unknown day was averaged as zero"
    assert by_name["Inv 1"]["days_unknown"] == 1
    assert by_name["Inv 1"]["daily_kwh"][1] is None
    assert out["underperformers"] == []


def test_fully_unknown_inverter_is_not_underperforming():
    """No readings at all is UNKNOWN — flagging it underperforming (or fine)
    invents a measurement."""
    from core.ae_analyst import summarize_ae_production
    out = summarize_ae_production(_mk_inverters(), {
        1: [None, None, None],
        2: [100.0, 100.0, 100.0],
        3: [100.0, 100.0, 100.0],
    })
    by_name = {r["name"]: r for r in out["inverters"]}
    assert by_name["Inv 1"]["avg_kwh"] is None
    assert by_name["Inv 1"]["underperforming"] is None
    assert by_name["Inv 1"]["pct_of_fleet"] is None
    assert "Inv 1" not in out["underperformers"]
    # Unknowns sort last, after every measured row.
    assert out["inverters"][-1]["name"] == "Inv 1"


def test_true_zero_still_flags_underperformer():
    """The None fix must not soften a REAL zero — a measured 0.0 is a dead
    inverter and stays flagged."""
    from core.ae_analyst import summarize_ae_production
    out = summarize_ae_production(_mk_inverters(), {
        1: [0.0, 0.0, 0.0],
        2: [100.0, 100.0, 100.0],
        3: [100.0, 100.0, 100.0],
    })
    by_name = {r["name"]: r for r in out["inverters"]}
    assert by_name["Inv 1"]["avg_kwh"] == 0.0
    assert by_name["Inv 1"]["underperforming"] is True
    assert "Inv 1" in out["underperformers"]
