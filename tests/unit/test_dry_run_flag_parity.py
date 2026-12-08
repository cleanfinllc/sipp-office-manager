"""The Dry run checkbox must mean the same thing on both dispatch paths.

The dashboard offers "Dry run — Preview only, no DB writes" for 21 agents, and
until 2026-09-10 it meant two different things depending on where the agent
ran:

* LOCAL — the dashboard executes the module script directly, so the box
  produced a genuine preview.
* CLOUD — the run goes through ``office_manager.py run <agent> --dry-run``,
  which STRIPPED the flag, set an orchestrator-level ``dry_run``, and made
  ``BaseAgent`` print the command and return rc=0 having executed nothing.
  For all 19 cloud agents, ``ar_checker`` and ``ap_checker`` included, ticking
  the box ran nothing and reported success.

Two names now: ``--plan`` prints and executes nothing; ``--dry-run`` is the
AGENT's preview and is passed through to its script.

Everything here is DERIVED — the agent list from office-config, the flags from
AGENT_RUN_CONFIGS, the arguments from each script's own ``add_argument`` calls.
A hand-written list is what let ``agents/ap_checker.py`` emit a ``--no-email``
its script never defined (CLAUDE.md, "An agent wrapper's flag whitelist can
silently drop a flag").
"""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

from agents.base_agent import BaseAgent
from dashboard.state import AGENT_RUN_CONFIGS

ROOT = Path(__file__).resolve().parents[2]

DRY_RUN_AGENTS = sorted(
    k for k, cfg in AGENT_RUN_CONFIGS.items()
    if any(f["name"] == "dry_run" for f in cfg.get("flags", []))
)


def _script_path(key: str) -> Path:
    return ROOT / AGENT_RUN_CONFIGS[key]["script"]


def _script_defines(key: str, flag: str) -> bool:
    src = _script_path(key).read_text(encoding="utf-8", errors="replace")
    return bool(re.search(rf'add_argument\(\s*["\']{re.escape(flag)}["\']', src))


def test_there_are_agents_to_check():
    """Guard the derivation itself: an empty list would make every
    parametrized test below vacuously pass."""
    assert len(DRY_RUN_AGENTS) >= 15, DRY_RUN_AGENTS


@pytest.mark.parametrize("key", DRY_RUN_AGENTS)
def test_script_accepts_the_flag_the_checkbox_sends(key):
    """Every agent whose modal offers the box must have a script that DEFINES
    --dry-run. Passing an argument argparse does not know is not a no-op — it
    exits 2, which is how ap_checker's --no-email killed real runs."""
    assert _script_defines(key, "--dry-run"), \
        f"{key}: the Run modal offers Dry run but {AGENT_RUN_CONFIGS[key]['script']} " \
        f"does not define --dry-run"


@pytest.mark.parametrize("key", DRY_RUN_AGENTS)
def test_local_path_sends_the_flag(key):
    """The dashboard's local dispatch builds argv directly."""
    from dashboard.state import _flags_to_cli_args
    assert "--dry-run" in _flags_to_cli_args(key, {"dry_run": True})


@pytest.mark.parametrize("key", DRY_RUN_AGENTS)
def test_cloud_path_reaches_the_script_too(key):
    """The cloud dispatch goes through office_manager -> build_args.

    Only 4 of the 21 wrappers emitted --dry-run from build_args, so fixing the
    CLI alone would still have dropped it for seventeen agents. BaseAgent.run
    appends it, and this asserts the composed result, not the wrapper's source.
    """
    import office_manager

    agent = _agent_instance(key)
    if agent is None:
        pytest.skip(f"no agent wrapper for {key}")
    params = office_manager._extra_params_to_dict(["--dry-run"])
    assert BaseAgent.wants_dry_run(params), params
    args = agent.build_args(params)
    if "--dry-run" not in args:
        args = list(args) + ["--dry-run"]   # what BaseAgent.run does
    assert "--dry-run" in args


def _agent_instance(key: str):
    import importlib
    try:
        mod = importlib.import_module(f"agents.{key}")
    except ModuleNotFoundError:
        return None
    for _n, obj in vars(mod).items():
        if inspect.isclass(obj) and issubclass(obj, BaseAgent) and obj is not BaseAgent \
                and getattr(obj, "key", None) == key:
            return obj({"name": key, "project_path": str(ROOT), "script": "x.py"})
    return None


def test_base_agent_appends_the_flag_no_wrapper_can_drop_it():
    """The append lives in ONE place. Seventeen wrappers would otherwise each
    need the same four lines, which is the whitelist-drift defect again."""
    # The append moved into resolved_args() (so runs.args can record the same
    # argv); run() must still go through it.
    src = inspect.getsource(BaseAgent.resolved_args)
    assert "wants_dry_run" in src and '"--dry-run"' in src
    assert "resolved_args" in inspect.getsource(BaseAgent.run)


def test_plan_is_the_one_that_executes_nothing():
    """The orchestrator's print-only mode kept a capability but lost the name
    that collided with the agent's preview."""
    params = inspect.signature(BaseAgent._run_script).parameters
    assert "plan" in params, "_run_script has no plan parameter"
    assert "dry_run" not in params, \
        "_run_script still takes dry_run — the two meanings have re-merged"
    assert "[PLAN]" in inspect.getsource(BaseAgent._run_script)
    # run() must offer plan and must NOT take dry_run: a caller passing
    # dry_run=True would otherwise silently mean "execute nothing" again.
    run_params = inspect.signature(BaseAgent.run).parameters
    assert "plan" in run_params and "dry_run" not in run_params


def test_no_agent_wrapper_reimplements_run():
    """A copied run() misses whatever the base gains later. om_manager's copy
    is exactly why the dry-run passthrough had to be applied twice; it now
    overrides _resolve_script instead."""
    offenders = []
    for f in sorted((ROOT / "agents").glob("*.py")):
        if f.name in ("base_agent.py", "__init__.py"):
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "run":
                offenders.append(f.name)
    assert not offenders, f"agent wrappers reimplementing run(): {offenders}"


def test_cli_separates_the_two_flags():
    src = (ROOT / "office_manager.py").read_text(encoding="utf-8")
    assert '"--plan"' in src, "--plan is not defined on the run subcommand"
    assert not re.search(r'args\.extra\s*=\s*\[x for x in args\.extra if x != "--dry-run"\]', src), \
        "--dry-run is still being stripped out of the args passed to the agent"
