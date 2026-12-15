"""Unit tests for QBO Class → project_co resolution.

QuickBooks Class names drift from legal entity names ("Mapelwood", "Bayport Hbr Solar
LLC", "EXAMPLE Capital"). Normalizing invoice_history downstream did not hold — the
next sync re-imported the drifted names and, because dedup keys on
(qbo_txn_id, project_co), it silently double-counted every re-imported row. Resolution has to
happen at ingest, which is what these tests pin.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py"


@pytest.fixture(scope="module")
def fq():
    spec = importlib.util.spec_from_file_location("fetch_qbo_costs", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def synthetic_entities(fq, monkeypatch):
    """The alias rules are under test, not this tenant's LLC list: entities
    come from a synthetic config (real names live only in config/local)."""
    real = fq.get_config
    ents = {"entities": [
        {"legal_name": "Crestline Harborview Solar LLC",
         "invoice_name_aliases": ["Crestline Harborview"]},
        {"legal_name": "Lakeside CC Solar LLC", "short_name": "Lakeside CC Solar"},
        {"legal_name": "Riverton Solar LLC", "short_name": "Riverton Solar"},
        {"legal_name": "Pine Hollow Grange Solar LLC",
         "invoice_name_aliases": ["Pine Hollow Grange"]},
        {"legal_name": "Maplewood Ave Solar LLC", "invoice_name_aliases": ["Mapelwood"]},
    ]}
    monkeypatch.setattr(fq, "get_config",
                        lambda name=None, *a, **k: ents if name == "entities" else real(name, *a, **k))


KNOWN = [
    "Fairhaven Solar LLC", "Pine Hollow Grange Solar LLC",
    "Bayport Harbor Solar LLC", "EX 1 Solar LLC",
    "Crestline Harborview Solar LLC", "Maplewood Ave Solar LLC",
    "Riverton Solar LLC", "Lakeside CC Solar LLC",
]


class _Row(dict):
    def __getitem__(self, k):
        return dict.__getitem__(self, k)


class _Conn:
    """Stub connection returning the known project list."""

    def __init__(self, known=None):
        self.known = known if known is not None else KNOWN
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "site_registry" in sql and "project_co" in sql:
            return [_Row(project_co=k) for k in self.known]
        return []

    def commit(self):
        pass


def _gemini(monkeypatch, payload):
    monkeypatch.setattr("core.gemini_helper.call_gemini_json", lambda *a, **k: payload)


# ── deterministic alias mapping ─────────────────────────────────────────────

@pytest.mark.parametrize("qbo_class,expected", [
    ("Crestline Harborview", "Crestline Harborview Solar LLC"),
    ("Lakeside CC Solar", "Lakeside CC Solar LLC"),
    ("Riverton Solar", "Riverton Solar LLC"),
    ("Pine Hollow Grange", "Pine Hollow Grange Solar LLC"),
])
def test_known_aliases_resolve_without_llm(fq, qbo_class, expected, monkeypatch):
    monkeypatch.setattr("core.gemini_helper.call_gemini_json",
                        lambda *a, **k: pytest.fail("LLM used for a known alias"))
    assert fq.canonical_project(qbo_class, fq._canonical_project_map()) == expected


@pytest.mark.parametrize("qbo_class", ["EXAMPLE Capital", "__unclassified__", "", None])
def test_non_entity_classes_return_none(fq, qbo_class):
    assert fq.canonical_project(qbo_class, fq._canonical_project_map()) is None


# ── Gemini classification ───────────────────────────────────────────────────

def test_match_returns_existing_entity(fq, monkeypatch):
    _gemini(monkeypatch, {"action": "match", "project_co": "Maplewood Ave Solar LLC",
                          "confidence": 0.9, "reason": "misspelling"})
    action, proj, _, conf, _ = fq.classify_unknown_class("Mapelwood", _Conn())
    assert (action, proj, conf) == ("match", "Maplewood Ave Solar LLC", 0.9)


def test_create_returns_new_entity(fq, monkeypatch):
    _gemini(monkeypatch, {"action": "create", "project_co": "Fresno Almond Solar LLC",
                          "short_name": "Fresno", "confidence": 0.95, "reason": "new"})
    action, proj, short, _, _ = fq.classify_unknown_class("Fresno Almond", _Conn())
    assert action == "create"
    assert proj == "Fresno Almond Solar LLC"
    assert short == "Fresno"


def test_parent_company_allocates(fq, monkeypatch):
    """The earlier decision to split parent costs across SPVs must survive."""
    _gemini(monkeypatch, {"action": "allocate", "project_co": "Example Capital LLC",
                          "confidence": 1.0, "reason": "holding company"})
    action, _, _, _, _ = fq.classify_unknown_class("EXAMPLE Capital", _Conn())
    assert action == "allocate"


def test_invented_match_target_falls_back_to_allocate(fq, monkeypatch):
    """A hallucinated entity must never be attributed to."""
    _gemini(monkeypatch, {"action": "match", "project_co": "Totally Made Up LLC",
                          "confidence": 0.99, "reason": "hallucination"})
    action, proj, _, _, reason = fq.classify_unknown_class("Whatever", _Conn())
    assert action == "allocate"
    assert proj is None
    assert "not recognized" in reason


def test_match_recovers_from_case_difference(fq, monkeypatch):
    _gemini(monkeypatch, {"action": "match", "project_co": "fairhaven solar llc",
                          "confidence": 0.9, "reason": "case"})
    action, proj, _, _, _ = fq.classify_unknown_class("Fairhaven Solar", _Conn())
    assert (action, proj) == ("match", "Fairhaven Solar LLC")


def test_create_of_existing_entity_becomes_match(fq, monkeypatch):
    """Prevents a duplicate SPV when the model picks 'create' for a known name."""
    _gemini(monkeypatch, {"action": "create", "project_co": "Riverton Solar LLC",
                          "confidence": 0.8, "reason": "dup"})
    action, proj, _, _, _ = fq.classify_unknown_class("Riverton", _Conn())
    assert (action, proj) == ("match", "Riverton Solar LLC")


def test_create_without_name_falls_back(fq, monkeypatch):
    _gemini(monkeypatch, {"action": "create", "project_co": "", "confidence": 0.9})
    assert fq.classify_unknown_class("Mystery", _Conn())[0] == "allocate"


def test_unknown_action_falls_back(fq, monkeypatch):
    _gemini(monkeypatch, {"action": "teleport", "project_co": "X", "confidence": 1.0})
    assert fq.classify_unknown_class("Mystery", _Conn())[0] == "allocate"


def test_gemini_failure_is_unavailable_not_a_verdict(fq, monkeypatch):
    """An outage must not be stored as an 'allocate' verdict (WS6 item 4): the
    caller allocates for this run only and persists nothing, so the class is
    asked about again once Gemini is back. (Pinned 'allocate' before — that was
    the defect: a one-hour outage became a permanent classification.)"""
    def _boom(*a, **k):
        raise RuntimeError("api down")
    monkeypatch.setattr("core.gemini_helper.call_gemini_json", _boom)
    action, proj, _, _, _ = fq.classify_unknown_class("Mystery", _Conn())
    assert action == "unavailable"
    assert proj is None


def test_empty_response_is_unavailable(fq, monkeypatch):
    _gemini(monkeypatch, None)
    assert fq.classify_unknown_class("Mystery", _Conn())[0] == "unavailable"


# ── kW allocation arithmetic ────────────────────────────────────────────────

def test_allocation_sums_exactly_to_total(fq):
    """Rounding must not leak cents — the earlier post-hoc split lost $0.02."""
    shares = {"A": 0.333333, "B": 0.333333, "C": 0.333334}
    rows = fq._allocate_by_kw(1000.00, shares, {"vendor": "V", "qbo_txn_id": "T1"})
    assert round(sum(r["amount"] for r in rows), 2) == 1000.00
    assert len(rows) == 3


def test_allocation_preserves_txn_id_for_dedup(fq):
    """upsert dedupes on (qbo:<id>, project_co); losing the id caused double-counting."""
    rows = fq._allocate_by_kw(100.0, {"A": 0.5, "B": 0.5}, {"qbo_txn_id": "TXN-9"})
    assert all(r["qbo_txn_id"] == "TXN-9" for r in rows)


@pytest.mark.parametrize("total", [0.01, 33.33, 12397.00, 99999.99])
def test_allocation_exact_for_real_kw_shares(fq, total):
    kw = {"Maplewood": 2750.0, "PineHollow": 1900, "Riverton": 1200, "Fairhaven": 1150,
          "EX9": 1100, "LakesideSD": 525.0, "Crestline": 480, "Bayport": 210.0}
    tot = sum(kw.values())
    shares = {k: v / tot for k, v in kw.items()}
    rows = fq._allocate_by_kw(total, shares, {"qbo_txn_id": "T"})
    assert round(sum(r["amount"] for r in rows), 2) == round(total, 2)
