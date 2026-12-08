"""save_config must write to config/local/, never the tracked config/.

OPEN_WORK.md item 4. Reads resolve config/local/ first; writes did not —
save_config wrote to the git-tracked `config/<name>.json`, so anything that
wrote tenant data through it landed in a file that would be committed.
"""
from __future__ import annotations

import json

from core import config_loader


def _monkeypatch_config_dir(monkeypatch, tmp_path):
    """Point config_loader's CONFIG_DIR at a temp dir so the test never touches
    the real repo config tree. _cache is reset so the write is seen fresh."""
    fake_root = tmp_path / "config"
    fake_root.mkdir(exist_ok=True)
    monkeypatch.setattr(config_loader, "CONFIG_DIR", fake_root)
    monkeypatch.setattr(config_loader, "_cache", {})


def test_save_config_writes_to_local_dir(monkeypatch, tmp_path):
    _monkeypatch_config_dir(monkeypatch, tmp_path)

    written = config_loader.save_config("company-profile", {"company_name": "ACME"})

    # The file must live under config/local/, not the tracked config/
    assert written == tmp_path / "config" / "local" / "company-profile.json"
    assert written.exists()
    assert not (tmp_path / "config" / "company-profile.json").exists(), (
        "save_config must never write to the tracked config/ directory"
    )


def test_saved_config_is_readable_back(monkeypatch, tmp_path):
    """The saved file must round-trip through get_config() — and get_config
    already resolves config/local/ first, so a write to local/ is exactly what
    reads expect."""
    _monkeypatch_config_dir(monkeypatch, tmp_path)

    config_loader.save_config("company-profile", {"company_name": "ACME"})
    assert config_loader.get_config("company-profile")["company_name"] == "ACME"


def test_save_does_not_shadow_an_existing_template(monkeypatch, tmp_path):
    """A save must not clobber the tracked template — both files may coexist,
    with the local copy winning for reads."""
    _monkeypatch_config_dir(monkeypatch, tmp_path)
    # Pre-create the tracked template as it would exist in the repo
    (tmp_path / "config" / "company-profile.json").write_text(
        '{"company_name": "CHANGE_ME"}\n', encoding="utf-8"
    )

    config_loader.save_config("company-profile", {"company_name": "ACME"})

    # Template is untouched
    assert json.loads(
        (tmp_path / "config" / "company-profile.json").read_text()
    )["company_name"] == "CHANGE_ME"
    # Local copy wins for reads
    assert config_loader.get_config("company-profile")["company_name"] == "ACME"