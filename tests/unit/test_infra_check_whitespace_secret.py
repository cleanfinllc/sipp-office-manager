"""A whitespace-seeded secret means "not configured", not "malformed JSON".

Found 2026-08-16 by the autonomous production loop. `/api/infra-check` reported
Plaid failing with `Expecting value: line 2 column 1 (char 1)` — which reads as
corrupt credentials. Plaid was fine; the secret had simply never been uploaded.

`deploy.py` skips a value-secret whose source env var is unset, and a backstop
loop then gives every version-less secret a WHITESPACE-ONLY version, because
Cloud Run refuses to create a revision whose secret-ref resolves to a secret
with no version (Secret Manager rejects a truly empty payload). deploy.py's own
comment states the contract: "Consumers strip; _real_secret() treats whitespace
as absent."

`_load_creds` did not honour it — `if raw:` is true for "\\n", so it fed a bare
newline to `json.loads`. The diagnosis cost was real: an unconfigured
integration presented as a corrupted one, pointing at the wrong fix.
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


@pytest.mark.parametrize("payload", ["\n", " ", "\t", "  \n  "])
def test_whitespace_secret_is_treated_as_absent(infra, monkeypatch, tmp_path, payload):
    """The backstop version must fall through, not raise a JSON error."""
    monkeypatch.setenv("SECRET_UNDER_TEST", payload)
    missing = tmp_path / "nope.json"
    with pytest.raises(FileNotFoundError):
        infra._load_creds("SECRET_UNDER_TEST", missing)


def test_whitespace_secret_falls_through_to_disk(infra, monkeypatch, tmp_path):
    """With a real file on disk, the backstop value must not shadow it."""
    monkeypatch.setenv("SECRET_UNDER_TEST", "\n")
    good = tmp_path / "creds.json"
    good.write_text('{"client_id": "abc"}', encoding="utf-8")
    assert infra._load_creds("SECRET_UNDER_TEST", good) == {"client_id": "abc"}


def test_a_real_secret_value_still_wins(infra, monkeypatch, tmp_path):
    """Guard against over-correcting: a genuine env value takes precedence."""
    monkeypatch.setenv("SECRET_UNDER_TEST", '{"client_id": "from-env"}')
    other = tmp_path / "creds.json"
    other.write_text('{"client_id": "from-disk"}', encoding="utf-8")
    assert infra._load_creds("SECRET_UNDER_TEST", other) == {"client_id": "from-env"}
