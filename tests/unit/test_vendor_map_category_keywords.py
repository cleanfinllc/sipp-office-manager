"""The vendor-map builder names no firm: a tenant's firms come from ap-config.

`_heuristic_category` used to carry a law firm's, an insurer's and an
accountant's names as string literals, so the public tree described one
tenant's service providers. Built-in keywords are generic words; a firm is
added under ap-config ``folder_category_keywords``.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def bvm(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "build_vendor_map_under_test", ROOT / "modules/ap-checker/scripts/build-vendor-map.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cfg = tmp_path / "ap-config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mod, "CONFIG_PATH", cfg)
    mod._cfg = cfg
    return mod


def test_generic_words_settle_a_category_without_config(bvm):
    assert bvm._heuristic_category("Acme Builders Risk Policy") == "Insurance"
    assert bvm._heuristic_category("2025 Tax Prep") == "Accounting"
    assert bvm._heuristic_category("OM - Alpha - Some Vendor") == "OM"
    assert bvm._heuristic_category("Zephyr Associates") is None


def test_a_tenant_adds_its_own_firms_in_config(bvm):
    assert bvm._heuristic_category("Zephyr Associates") is None
    bvm._cfg.write_text(json.dumps(
        {"folder_category_keywords": {"Accounting": ["Zephyr"], "Surveying": ["plumb line"]}}),
        encoding="utf-8")
    assert bvm._heuristic_category("Zephyr Associates") == "Accounting"
    assert bvm._heuristic_category("Plumb Line Survey Co") == "Surveying"


def test_a_placeholder_or_unreadable_config_adds_nothing(bvm):
    bvm._cfg.write_text(json.dumps(
        {"folder_category_keywords": {"Accounting": ["CHANGE_ME", ""]}}), encoding="utf-8")
    assert bvm._category_keywords()["Accounting"] == ["tax prep"]
    bvm._cfg.write_text("not json", encoding="utf-8")
    assert bvm._category_keywords() == bvm._CATEGORY_KEYWORDS


def test_built_in_keywords_are_single_generic_phrases(bvm):
    for words in bvm._CATEGORY_KEYWORDS.values():
        assert words and all(w == w.lower() for w in words)
