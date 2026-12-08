"""Shape checks for dashboard AGENT_RUN_CONFIGS.

A missing bracket in this table is silently valid Python — a stray flag dict gets
swallowed into a dropdown's `options` list — but it makes /api/execute/<agent>
raise KeyError('value') and return an HTML 500, which the run popup used to render
as "Completed ✓". Guard the shape instead of trusting the literal.
"""
from __future__ import annotations

import pytest

from dashboard.app import AGENT_RUN_CONFIGS, ROOT, _flags_to_cli_args
from dashboard.state import OPTION_SOURCES

FLAG_TYPES = {"bool", "int", "str", "month", "mmyyyy", "dropdown"}


def _agent_keys():
    return sorted(AGENT_RUN_CONFIGS)


@pytest.mark.parametrize("agent_key", _agent_keys())
def test_agent_entry_has_script_and_flags(agent_key):
    cfg = AGENT_RUN_CONFIGS[agent_key]
    assert isinstance(cfg.get("script"), str) and cfg["script"], f"{agent_key}: no script"
    assert isinstance(cfg.get("flags"), list), f"{agent_key}: flags must be a list"


@pytest.mark.parametrize("agent_key", _agent_keys())
def test_flag_defs_are_well_formed(agent_key):
    seen = set()
    for flag in AGENT_RUN_CONFIGS[agent_key]["flags"]:
        assert isinstance(flag, dict), f"{agent_key}: flag is not a dict: {flag!r}"
        for key in ("name", "type", "label"):
            assert key in flag, f"{agent_key}: flag {flag!r} missing {key!r}"
        assert flag["type"] in FLAG_TYPES, f"{agent_key}.{flag['name']}: bad type {flag['type']!r}"
        assert flag["name"] not in seen, f"{agent_key}: duplicate flag {flag['name']!r}"
        seen.add(flag["name"])


@pytest.mark.parametrize("agent_key", _agent_keys())
def test_dropdown_options_are_value_label_pairs(agent_key):
    """Every dropdown option must carry both keys — this is the exact defect that
    made om_manager and lender_packager un-runnable from the dashboard."""
    for flag in AGENT_RUN_CONFIGS[agent_key]["flags"]:
        if flag["type"] != "dropdown":
            continue
        source = flag.get("options_source")
        if source:
            # A dropdown whose choices depend on the database and the caller's
            # entitled portfolios cannot list them here. What IS checkable at
            # declaration time: the named resolver exists (a typo would render
            # an empty select and read as "no project companies"), and the
            # default is blank — any other default names a value nobody can
            # confirm is still selectable.
            assert source in OPTION_SOURCES, \
                f"{agent_key}.{flag['name']}: unknown options_source {source!r}"
            assert "options" not in flag, \
                f"{agent_key}.{flag['name']}: has both options and options_source"
            assert flag["default"] == "", \
                f"{agent_key}.{flag['name']}: dynamic dropdown default must be blank"
            continue
        options = flag.get("options")
        assert options, f"{agent_key}.{flag['name']}: dropdown with no options"
        for opt in options:
            assert isinstance(opt, dict), f"{agent_key}.{flag['name']}: option not a dict: {opt!r}"
            assert set(opt) == {"value", "label"}, \
                f"{agent_key}.{flag['name']}: option keys {sorted(opt)} != ['label', 'value']"
        values = [o["value"] for o in options]
        assert flag["default"] in values, \
            f"{agent_key}.{flag['name']}: default {flag['default']!r} not among options"


@pytest.mark.parametrize("agent_key", _agent_keys())
def test_defaults_build_cli_args_without_error(agent_key):
    """Submitting the popup untouched must not raise — this is what /api/execute does."""
    defaults = {f["name"]: f["default"] for f in AGENT_RUN_CONFIGS[agent_key]["flags"]}
    _flags_to_cli_args(agent_key, defaults)


@pytest.mark.parametrize("agent_key", _agent_keys())
def test_every_dropdown_option_is_accepted(agent_key):
    for flag in AGENT_RUN_CONFIGS[agent_key]["flags"]:
        if flag["type"] != "dropdown":
            continue
        if flag.get("options_source"):
            # Resolving needs a database. The equivalent round-trip for a
            # dynamic dropdown — resolved option accepted, anything else
            # rejected — is driven against a stub in
            # tests/unit/test_run_config_single_source.py.
            continue
        for opt in flag["options"]:
            args = _flags_to_cli_args(agent_key, {flag["name"]: opt["value"]})
            cli_flag = "--" + flag["name"].replace("_", "-")
            if opt["value"] == "":
                assert cli_flag not in args
            else:
                assert args[args.index(cli_flag) + 1] == opt["value"]


@pytest.mark.parametrize("agent_key", _agent_keys())
def test_script_path_exists(agent_key):
    script = ROOT / AGENT_RUN_CONFIGS[agent_key]["script"]
    assert script.exists(), f"{agent_key}: script missing: {AGENT_RUN_CONFIGS[agent_key]['script']}"


# ── Dashboard agent grouping ────────────────────────────────────────────────
#
# AGENT_GROUPS drives the status matrix on the dashboard. It lived unguarded, so
# the three Local Services — the agents that need a local interactive runtime and
# are marked cloud_run: false for that reason — sat scattered through "Payables &
# Cash" and "Platform" as if they were ordinary cloud agents.

import re

from core import config_loader


def _agent_groups() -> list[tuple[str, list[str]]]:
    """Parse the AGENT_GROUPS literal out of dashboard.html.

    It is a JS literal in the template rather than server-side data, so this
    reads it the only way a test can. A parse failure is a real failure — it
    means the literal moved and this guard stopped guarding anything.
    """
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    block = re.search(r"const AGENT_GROUPS = \[(.*?)\n    \];", html, re.S)
    assert block, "AGENT_GROUPS literal not found in dashboard.html"
    groups = []
    for name, keys in re.findall(r"\['([^']+)',\s*\[([^\]]*)\]\]", block.group(1)):
        groups.append((name, re.findall(r"'([^']+)'", keys)))
    assert groups, "AGENT_GROUPS parsed empty"
    return groups


def test_no_agent_appears_in_two_groups():
    seen: dict[str, str] = {}
    for group, keys in _agent_groups():
        for key in keys:
            assert key not in seen, f"{key} is in both {seen[key]!r} and {group!r}"
            seen[key] = group


def test_every_managed_agent_is_grouped():
    """An ungrouped agent silently falls into the template's "Other" bucket.

    Scoped to managed agents — the ones office-config declares. `rag_index` and
    `warehouse` are runnable maintenance scripts, not agents, and belong in
    "Other"; asserting over all of AGENT_RUN_CONFIGS would force them into a
    business category to keep the test quiet.
    """
    agents = config_loader.get_config("office-config").get("agents", {})
    managed = set(AGENT_RUN_CONFIGS) & set(agents)
    grouped = {k for _, keys in _agent_groups() for k in keys}
    missing = sorted(managed - grouped)
    assert not missing, f"managed agents missing from AGENT_GROUPS: {missing}"


def test_local_services_group_holds_only_local_only_agents():
    """Membership must agree with office-config: a Local Service is cloud_run: false.

    Catches both directions — a cloud agent parked in Local Services, and an
    agent whose cloud_run flag was flipped without moving it out.
    """
    agents = config_loader.get_config("office-config").get("agents", {})
    local_group = dict(_agent_groups()).get("Local Services")
    assert local_group, "no 'Local Services' group in AGENT_GROUPS"
    for key in local_group:
        cfg = agents.get(key)
        if not cfg:
            continue  # sanitized template may not carry every tenant agent
        assert cfg.get("cloud_run") is False, \
            f"{key} is in Local Services but office-config has cloud_run={cfg.get('cloud_run')!r}"


# ── bank_downloader: the date range and bank picker reach run-monthly.py ────
#
# They lived on the :5051 mini-dashboard, deleted 2026-07-25 without being
# carried into the Run modal, so for three months the only possible run was
# "previous month, all banks".

def test_bank_downloader_modal_offers_the_date_range_and_bank():
    names = {f["name"] for f in AGENT_RUN_CONFIGS["bank_downloader"]["flags"]}
    assert {"start_date", "end_date", "bank", "dry_run"} <= names, names


def test_bank_downloader_dates_map_to_the_scripts_mm_yyyy_flags():
    args = _flags_to_cli_args("bank_downloader",
                              {"start_date": "08-2026", "end_date": "09-2026", "bank": "bank_1"})
    assert args == ["--start-date", "08-2026", "--end-date", "09-2026", "--bank", "bank_1"]


@pytest.mark.parametrize("bad", ["2026-09", "13-2026", "00-2026", "9-2026", "Sept"])
def test_bank_downloader_rejects_a_month_the_script_would_misparse(bad):
    """parse_month_range splits MM-YYYY with no range check: '2026-09' would
    silently become month 2026."""
    with pytest.raises(ValueError):
        _flags_to_cli_args("bank_downloader", {"start_date": bad})


def test_bank_downloader_blank_dates_mean_the_script_defaults():
    assert _flags_to_cli_args("bank_downloader", {"start_date": "", "end_date": "", "bank": ""}) == []


def test_bank_downloader_bank_options_match_the_scripts_choices():
    import re
    src = (ROOT / "modules" / "bank-downloader" / "scripts" / "run-monthly.py").read_text()
    m = re.search(r'"--bank",\s*choices=\[([^\]]+)\]', src)
    assert m, "run-monthly.py --bank choices not found"
    script_choices = set(re.findall(r'"(bank_\d)"', m.group(1)))
    flag = next(f for f in AGENT_RUN_CONFIGS["bank_downloader"]["flags"] if f["name"] == "bank")
    modal_choices = {o["value"] for o in flag["options"] if o["value"]}
    assert modal_choices == script_choices
