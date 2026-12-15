"""The Enphase check must not claim "auth ok" when auth never happened.

Found 2026-08-16 by the autonomous production loop, settled by the operator's
developer-portal evidence: every v4 method showed **0 hits** for the whole day,
yet the check reported "Enphase auth ok path failed: no systems returned".

The chain: `_maybe_refresh()` fails (refresh-token chain burned by F-6 — a
cloud run consumed the token and could not persist the replacement) →
`_api_get` returns None → `list_sites()` maps None to `[]` → the check raises a
message asserting an auth success that never occurred. The OAuth token endpoint
is not among the portal's per-method counters, so a dead refresh token produces
exactly the 0-hit pattern observed.

Cost of the wrong message: the diagnosis chased "authorized account returns no
systems" (homeowner-vs-developer account theory) when the real fault was two
steps earlier. The check must distinguish "could not authenticate" from
"authenticated and the tenant has no systems" — they have different fixes and
different owners.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py"


@pytest.fixture(scope="module")
def infra():
    spec = importlib.util.spec_from_file_location("run_infra_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


class _FakeEnphase:
    def __init__(self, refresh_ok: bool, sites: list):
        self._refresh_ok = refresh_ok
        self._sites = sites

    def _has_credentials(self) -> bool:
        return True

    def _maybe_refresh(self) -> bool:
        return self._refresh_ok

    def list_sites(self) -> list:
        return self._sites if self._refresh_ok else []


def _run_check(infra, monkeypatch, provider) -> str | None:
    import core.providers.monitoring.factory as factory
    monkeypatch.setattr(factory, "get_monitoring_provider",
                        lambda name, **kw: provider)
    # The check loads .env.local into os.environ (right for an agent run);
    # here it would leak every secret in it, and DEPLOY_PROFILE=cloud, into
    # every later test of the session.
    monkeypatch.setattr(infra, "_load_env_local", lambda: None)
    return infra.check_enphase_v4()


def test_refresh_failure_is_reported_as_auth_not_systems(infra, monkeypatch):
    """A burned refresh token must surface as an AUTH failure."""
    with pytest.raises(RuntimeError) as exc:
        _run_check(infra, monkeypatch, _FakeEnphase(refresh_ok=False, sites=[]))
    msg = str(exc.value)
    assert "no systems returned" not in msg, (
        "a token-refresh failure was reported as an empty system list — the "
        "message that sent the diagnosis down the wrong path"
    )
    assert "refresh" in msg.lower() or "auth" in msg.lower()
    assert "enphase_oauth_setup" in msg, (
        "the auth-failure message should name the re-auth script, the way the "
        "QBO and PowerTrack checks name theirs"
    )


def test_zero_systems_after_real_auth_keeps_the_original_message(infra, monkeypatch):
    """When auth genuinely succeeds, an empty list is still a failure —
    and now the 'auth ok' claim is actually true."""
    with pytest.raises(RuntimeError) as exc:
        _run_check(infra, monkeypatch, _FakeEnphase(refresh_ok=True, sites=[]))
    assert "no systems returned" in str(exc.value)


def test_healthy_path_still_passes(infra, monkeypatch):
    assert _run_check(
        infra, monkeypatch,
        _FakeEnphase(refresh_ok=True, sites=[{"site_id": "1"}])) is None
