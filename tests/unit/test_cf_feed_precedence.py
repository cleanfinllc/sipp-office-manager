"""Pins the API-primary / brief-fallback feed precedence.

The owner's requirement: the Gmail daily-brief path runs ONLY when the
PowerTrack API call fails. The old code ran the brief unconditionally and
skipped the API whenever ANY site-level cf_daily_summary row existed for the
date, so the brief's values (Harborview zeros) stood unchallenged on reruns.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = REPO_ROOT / "modules" / "om-manager" / "scripts" / "1-parse-alsoEnergy.py"


def _load_module():
    if sys.modules.get("parse_alsoenergy"):
        return sys.modules["parse_alsoenergy"]
    spec = importlib.util.spec_from_file_location("parse_alsoenergy", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO_ROOT))
    spec.loader.exec_module(mod)
    sys.modules["parse_alsoenergy"] = mod
    return mod


_parse = _load_module()


class _FakeConn:
    def __init__(self, api_rows_exist: bool):
        self._api = api_rows_exist

    def execute(self, sql, params=None):
        if "inverter_cf_daily" in sql.lower() and "source in" in sql.lower():
            return SimpleNamespace(fetchone=lambda: (True if self._api else None))
        return SimpleNamespace(fetchone=lambda: None)


def test_should_fetch_api_skip_when_api_rows_exist():
    assert _parse._should_fetch_api(True, False) == "skip"


def test_should_fetch_api_force_overrides_existing_history():
    assert _parse._should_fetch_api(True, True) == "api"


def test_should_fetch_api_no_history_means_api():
    assert _parse._should_fetch_api(False, False) == "api"


def test_api_gate_queries_inverter_cf_daily_provenance():
    assert _parse._api_rows_exist(_FakeConn(True), "2026-08-07") is True
    assert _parse._api_rows_exist(_FakeConn(False), "2026-08-07") is False


def test_process_cf_api_returns_error_dict_never_none(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("auth failed [401]")

    monkeypatch.setattr(_parse, "_AE_LIB_OK", True)
    monkeypatch.setattr(_parse, "_load_ae_credentials", lambda cfg: ("u", "p"))
    monkeypatch.setattr(_parse, "fetch_hourly_cf", _boom)
    result = _parse.process_cf_api(
        SimpleNamespace(execute=lambda *a, **k: SimpleNamespace(fetchone=lambda: None)),
        {"thresholds": {"sun_hours_productive_cf_threshold_pct": 1.0}},
        "2026-08-07", False,
    )
    assert result is not None and result.get("ok") is False
    assert result.get("error"), "failure must carry a loud error message"


def test_run_cf_for_date_api_ok_on_success(monkeypatch):
    monkeypatch.setattr(_parse, "_api_rows_exist", lambda conn, d: False)
    monkeypatch.setattr(
        _parse, "process_cf_api",
        lambda conn, cfg, d, dry, gmail_service=None: {"ok": True, "sites": 26},
    )
    called = {"brief": False}
    monkeypatch.setattr(
        _parse, "_process_brief_for_date",
        lambda *a, **k: called.__setitem__("brief", True),
    )
    summary = _parse._run_cf_for_date(SimpleNamespace(), {}, None, "2026-08-07", False)
    assert summary["status"] == "api_ok"
    assert called["brief"] is False, "brief must NOT run when the API succeeds"


def test_run_cf_for_date_brief_fallback_on_failure(monkeypatch):
    monkeypatch.setattr(_parse, "_api_rows_exist", lambda conn, d: False)
    monkeypatch.setattr(
        _parse, "process_cf_api",
        lambda conn, cfg, d, dry, gmail_service=None: {"ok": False, "error": "boom"},
    )
    brief_called = []
    monkeypatch.setattr(
        _parse, "_process_brief_for_date",
        lambda *a, **k: brief_called.append(True) or True,
    )
    summary = _parse._run_cf_for_date(
        SimpleNamespace(execute=lambda *a, **k: SimpleNamespace(fetchone=lambda: None)),
        {}, None, "2026-08-07", True,
    )
    assert summary["status"] == "brief_fallback"
    assert brief_called == [True], "brief must run when the API fails"


def test_run_cf_for_date_skips_when_api_rows_exist(monkeypatch):
    monkeypatch.setattr(_parse, "_api_rows_exist", lambda conn, d: True)
    called = {"api": False}
    monkeypatch.setattr(
        _parse, "process_cf_api",
        lambda *a, **k: called.__setitem__("api", True),
    )
    summary = _parse._run_cf_for_date(SimpleNamespace(), {}, None, "2026-08-07", False)
    assert summary["status"] == "skipped"
    assert called["api"] is False