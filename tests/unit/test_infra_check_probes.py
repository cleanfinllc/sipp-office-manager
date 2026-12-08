"""infra_check probes must prove the credential, and --json must still record.

WS7 item 11. RED=2 / YELLOW=0 and the printed exit-code note are untouched
(see test_infra_check_exit_contract.py).
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py"


@pytest.fixture(scope="module")
def infra():
    spec = importlib.util.spec_from_file_location("run_infra_check_probes", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Plaid ──────────────────────────────────────────────────────────────────


def _plaid(infra, monkeypatch, cfg, responses, tokens_file=None):
    """responses: {access_token: (status, body)} — Plaid's real error shape is a
    400 with an error_code body."""
    monkeypatch.setattr(infra, "_load_creds", lambda env, *paths: cfg if "CONFIG" in env else (
        tokens_file if tokens_file is not None else (_ for _ in ()).throw(FileNotFoundError("none"))))
    calls = []

    def post(c, path, payload, timeout=15):
        calls.append((path, payload["access_token"]))
        r = responses[payload["access_token"]]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(infra, "_plaid_post", post)
    return calls


CFG = {"client_id": "cid", "secret": "sec", "environment": "production",
       "access_tokens": {"bank_1": "tok-a", "bank_2": "tok-b"}}


def test_plaid_calls_a_read_endpoint_per_token_and_passes(infra, monkeypatch):
    calls = _plaid(infra, monkeypatch, CFG, {"tok-a": (200, {}), "tok-b": (200, {})})
    assert infra.check_plaid() is None
    assert calls == [("/accounts/get", "tok-a"), ("/accounts/get", "tok-b")]


def test_plaid_expired_bank_link_fails_naming_the_bank(infra, monkeypatch):
    body = {"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "the login details changed"}
    _plaid(infra, monkeypatch, CFG, {"tok-a": (200, {}), "tok-b": (400, body)})
    with pytest.raises(RuntimeError) as e:
        infra.check_plaid()
    msg = str(e.value)
    assert "bank_2" in msg and "ITEM_LOGIN_REQUIRED" in msg and "1 of 2" in msg
    assert "tok-b" not in msg  # never echo a token into the log / DB row


def test_plaid_unreachable_is_a_failure_not_a_pass(infra, monkeypatch):
    _plaid(infra, monkeypatch, CFG, {"tok-a": OSError("timed out"), "tok-b": (200, {})})
    with pytest.raises(RuntimeError, match="unreachable"):
        infra.check_plaid()


def test_plaid_keys_without_any_token_is_a_warning_not_a_pass(infra, monkeypatch):
    _plaid(infra, monkeypatch, {"client_id": "c", "secret": "s"}, {})
    out = infra.check_plaid()
    assert isinstance(out, str) and "no Plaid access tokens" in out


def test_plaid_missing_keys_still_fail(infra, monkeypatch):
    _plaid(infra, monkeypatch, {"client_id": "", "secret": ""}, {})
    with pytest.raises(RuntimeError, match="missing"):
        infra.check_plaid()


def test_plaid_tokens_file_entries_are_probed_too(infra, monkeypatch):
    calls = _plaid(infra, monkeypatch, {"client_id": "c", "secret": "s"},
                   {"tok-file": (200, {})},
                   tokens_file={"bank_9": {"access_token": "tok-file", "item_id": "i"}})
    assert infra.check_plaid() is None
    assert calls == [("/accounts/get", "tok-file")]


def test_plaid_post_uses_the_environment_host(infra, monkeypatch):
    import urllib.request

    seen = {}

    class R:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout=0):
        seen["url"], seen["body"] = req.full_url, json.loads(req.data)
        return R()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    infra._plaid_post({"client_id": "c", "secret": "s", "environment": "sandbox"},
                      "/accounts/get", {"access_token": "t"})
    assert seen["url"] == "https://sandbox.plaid.com/accounts/get"
    assert seen["body"] == {"client_id": "c", "secret": "s", "access_token": "t"}


# ── PowerTrack ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", [404, 405])
def test_powertrack_allow_list_is_healthy(infra, code):
    assert infra._judge_powertrack_status(code) is None


@pytest.mark.parametrize("code", [400, 401, 403, 429, 500, 502, 503])
def test_powertrack_any_other_error_status_fails(infra, code):
    with pytest.raises(RuntimeError):
        infra._judge_powertrack_status(code)


# ── --json still records ───────────────────────────────────────────────────


def _main_with(infra, monkeypatch, written, *, boom=False):
    ok = {"check_name": "gemini_api", "display_name": "Gemini", "category": "llm",
          "status": "pass", "response_ms": 1, "error_msg": None, "details": None}
    monkeypatch.setattr(infra, "CHECKS", [("gemini_api", "Gemini", "llm", lambda: None)])
    monkeypatch.setattr(infra, "_run_check", lambda *a: dict(ok))

    def write(results):
        if boom:
            raise RuntimeError("db down")
        written.append(results)

    monkeypatch.setattr(infra, "write_results", write)


def test_json_mode_writes_results_before_returning(infra, monkeypatch, capsys):
    written = []
    _main_with(infra, monkeypatch, written)
    assert infra.main(["--json"]) == 0
    assert len(written) == 1, "--json used to return before write_results"
    assert '"overall": "green"' in capsys.readouterr().out


def test_json_mode_survives_a_down_history_table(infra, monkeypatch, capsys):
    _main_with(infra, monkeypatch, [], boom=True)
    assert infra.main(["--json"]) == 0
    cap = capsys.readouterr()
    assert '"overall"' in cap.out and "db down" in cap.err


def test_plain_mode_still_raises_when_it_cannot_record(infra, monkeypatch):
    _main_with(infra, monkeypatch, [], boom=True)
    with pytest.raises(RuntimeError, match="db down"):
        infra.main([])


def test_exit_contract_and_note_are_unchanged(infra):
    assert infra.EXIT_CODE == {"green": 0, "yellow": 0, "red": 2}
    assert "BY DESIGN" in infra._EXIT_NOTE["yellow"]
