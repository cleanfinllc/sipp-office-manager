"""The run-modal field spec has ONE definition, and its dynamic dropdowns work.

`dashboard/state.py::AGENT_RUN_CONFIGS` and a hand-maintained
`AGENT_RUN_CONFIGS_JS` literal in `dashboard/templates/dashboard.html` were
two copies of the same structure. They drifted exactly as duplicated
definitions do:

* bess_sizing's `llc` help text differed between them ("Project Co (required)"
  in the template the browser rendered, "Project Co to size for (required)" in
  the Python the server validated against);
* the 2026-08-19 project-company dropdown fix (c5ad119) reached the Storage →
  Sizing Calculator page's `#bess-site` select, while the Run modal — a second
  surface for the same calculator — kept a free-text box. The autonomous
  scenario passed the whole time because it drove the page, not the modal.

So the browser now renders from the server's definition, and the options for a
flag whose choices depend on the database and the caller's entitled portfolios
are resolved server-side, where they can also be VALIDATED — the value becomes
argv.
"""

import re
from pathlib import Path

import pytest

from dashboard.state import (
    AGENT_RUN_CONFIGS,
    OPTION_SOURCES,
    _flags_to_cli_args,
    resolve_flag_options,
    resolved_run_configs,
)

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "dashboard" / "templates" / "dashboard.html"
OPS = ROOT / "dashboard" / "blueprints" / "ops.py"
OM = ROOT / "dashboard" / "blueprints" / "om.py"

SITES = [
    {"value": "Alpha Solar LLC", "label": "Alpha Solar LLC",
     "prefill": {"peak_kw": 250, "annual_kwh": 400000}},
    {"value": "Beta Solar LLC", "label": "Beta Solar LLC", "prefill": {}},
]


@pytest.fixture()
def fake_sites(monkeypatch):
    monkeypatch.setitem(OPTION_SOURCES, "spv_sizing_defaults", lambda: list(SITES))
    return SITES


# ── the drift guard ───────────────────────────────────────────────────────────

def test_template_carries_no_literal_flag_spec():
    """The defect this file exists to prevent. A `{name:"x", type:"y"...}`
    literal in the template is a second definition of a server-owned
    structure, and it will drift."""
    text = TEMPLATE.read_text(encoding="utf-8")
    literals = re.findall(r'\{\s*name\s*:\s*"[a-z_]+"\s*,\s*type\s*:\s*"', text)
    assert not literals, (
        f"{len(literals)} run-flag literal(s) reappeared in dashboard.html — "
        "the spec belongs to dashboard/state.py and reaches the browser via "
        "/api/run-configs")


def test_template_loads_the_spec_from_the_server():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "/api/run-configs" in text
    assert "loadRunConfigs" in text


def test_run_configs_are_loaded_before_the_ui_renders():
    """The agent card's Run button is gated on AGENT_RUN_CONFIGS_JS[key], so
    rendering before the fetch resolves hides Run on every agent."""
    text = TEMPLATE.read_text(encoding="utf-8")
    m = re.search(r'await Promise\.all\(\[([^\]]+)\]\)', text)
    assert m, "expected the init Promise.all"
    assert "loadRunConfigs()" in m.group(1), (
        "loadRunConfigs must be awaited alongside the other loaders")


def test_endpoint_exists_and_is_role_guarded():
    text = OPS.read_text(encoding="utf-8")
    assert '@ops_bp.route("/api/run-configs")' in text
    idx = text.index('@ops_bp.route("/api/run-configs")')
    assert "@require_role(" in text[idx:idx + 400]


def test_sizing_defaults_query_has_one_definition():
    """The Sizing Calculator page and the modal's dropdown must read the same
    query — a second copy recreates the split this change removes."""
    text = OM.read_text(encoding="utf-8")
    assert text.count("FROM site_registry sr ") == 1, (
        "the SPV sizing-defaults query appears more than once")
    assert "def storage_sizing_defaults()" in text


# ── resolved_run_configs ──────────────────────────────────────────────────────

def test_every_agent_is_served(fake_sites):
    served = resolved_run_configs()
    assert set(served) == set(AGENT_RUN_CONFIGS), (
        "the browser must receive a spec for every runnable agent")


def test_script_paths_are_not_served(fake_sites):
    for key, cfg in resolved_run_configs().items():
        assert "script" not in cfg, f"{key} leaks its script path to the client"
        assert set(cfg) == {"flags"}, key


def test_dynamic_options_are_resolved_and_the_source_is_not_leaked(fake_sites):
    llc = _llc_flag(resolved_run_configs())
    assert llc["type"] == "dropdown"
    assert [o["value"] for o in llc["options"]] == [s["value"] for s in SITES]
    # The client renders options; it has no use for the resolver's name.
    assert "options_source" not in llc


def test_options_carry_the_prefill_the_calculator_needs(fake_sites):
    """The point of the dropdown: picking a company populates the
    calculator, which is what the Sizing Calculator page already did."""
    llc = _llc_flag(resolved_run_configs())
    first = llc["options"][0]
    assert first["prefill"]["peak_kw"] == 250
    assert first["prefill"]["annual_kwh"] == 400000


def test_static_dropdowns_still_work(fake_sites):
    """Agents with a hand-written options list must be unaffected."""
    served = resolved_run_configs()
    static = [
        (key, f) for key, cfg in served.items() for f in cfg["flags"]
        if f["type"] == "dropdown" and f["name"] != "llc"
    ]
    assert static, "expected at least one static dropdown to still exist"
    for key, flag in static:
        assert flag.get("options"), f"{key}.{flag['name']} lost its options"


def test_an_unreachable_resolver_yields_an_empty_field_not_a_500(monkeypatch):
    """A database outage must not blank the entire run modal: an empty option
    list is visible to the operator, a missing field is not."""
    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setitem(OPTION_SOURCES, "spv_sizing_defaults", _boom)
    llc = _llc_flag(resolved_run_configs())
    assert llc["options"] == []


def test_unknown_options_source_raises():
    assert resolve_flag_options({"options": [{"value": "a"}]}) == [{"value": "a"}]
    with pytest.raises(ValueError):
        resolve_flag_options({"options_source": "no_such_source"})


# ── validation: the value becomes argv ────────────────────────────────────────

def test_a_valid_project_company_is_accepted(fake_sites):
    args = _flags_to_cli_args("bess_sizing", {"llc": "Alpha Solar LLC"})
    assert args[:2] == ["--llc", "Alpha Solar LLC"]


def test_a_value_outside_the_resolved_options_is_rejected(fake_sites):
    """The browser does not decide what is selectable. Before this change the
    field was free text, so anything matching a loose regex reached argv."""
    with pytest.raises(ValueError):
        _flags_to_cli_args("bess_sizing", {"llc": "Not An Entitled LLC"})


def test_blank_is_allowed_through_to_the_agent(fake_sites):
    """Requiredness is the agent's to enforce; the modal must not silently
    substitute a company the operator did not choose."""
    assert _flags_to_cli_args("bess_sizing", {"llc": ""}) == []


def _llc_flag(served: dict) -> dict:
    return next(f for f in served["bess_sizing"]["flags"] if f["name"] == "llc")
