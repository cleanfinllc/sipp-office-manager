"""Flags reach the script, and ``--dry-run`` means it (WS3 / D7).

Replaces ``test_ap_checker_flag_parity.py``, which guarded one wrapper's
hand-written whitelist. The defect class is the same for every agent: the
dashboard runs a module script directly (locally), while Cloud Run goes through
``office_manager.py run <agent> <flags>`` -> ``build_args``. A flag a wrapper
did not whitelist was dropped silently in production, and a flag a wrapper
emitted that the script did not define exited 2. Neither side sees the other.

So nothing here restates a flag list. Agents come from ``AGENT_RUN_CONFIGS``,
flags from the Run modal, and what a script accepts from its own
``add_argument`` calls (``core/script_flags.py``, AST).
"""
from __future__ import annotations

import ast
import importlib
import inspect
import sys
from pathlib import Path

import pytest

from agents.base_agent import BaseAgent, InvalidParams
from core import config_loader
from core.script_flags import long_options, norm, script_flags
from dashboard.state import AGENT_RUN_CONFIGS

ROOT = Path(__file__).resolve().parents[2]


def _wrapper_class(key: str):
    try:
        mod = importlib.import_module(f"agents.{key}")
    except ModuleNotFoundError:
        return None
    for _n, obj in vars(mod).items():
        if (inspect.isclass(obj) and issubclass(obj, BaseAgent)
                and obj is not BaseAgent and getattr(obj, "key", None) == key):
            return obj
    return None


def _agent(key: str):
    cls = _wrapper_class(key)
    cfg = config_loader.get_config("office-config").get("agents", {}).get(key)
    if cfg:
        conf = {"project_path": str(ROOT / cfg["project_path"]),
                "script": cfg["script"].replace("\\", "/"),
                "default_args": list(cfg.get("default_args", []))}
    else:
        conf = {"project_path": str(ROOT), "script": AGENT_RUN_CONFIGS[key]["script"]}
    return cls(conf)


AGENTS = sorted(k for k in AGENT_RUN_CONFIGS if _wrapper_class(k) is not None)
MODAL_FLAGS = [(k, f) for k in AGENTS for f in AGENT_RUN_CONFIGS[k]["flags"]]


def _modal_script(key: str) -> Path:
    """The script the modal's flags are defined against (what the dashboard
    runs locally)."""
    return ROOT / AGENT_RUN_CONFIGS[key]["script"]


def _sample(flag: dict, key: str | None = None) -> str | bool:
    """A value valid for the modal type AND the script's own argparse type."""
    t = flag["type"]
    if t == "str" and key is not None:
        cli = "--" + flag["name"].replace("_", "-")
        spec = next((f for f in script_flags(_modal_script(key)) if cli in f.opts), None)
        if spec is not None and spec.type_name in ("int", "float"):
            return "7"
    return {"bool": True, "int": "7", "month": "2026-01", "mmyyyy": "01-2026"}.get(
        t, ("1" if t == "dropdown" else "abc"))


def test_the_derivation_found_agents_and_flags():
    """An empty parametrisation would make every check below vacuous."""
    assert len(AGENTS) >= 20, AGENTS
    assert len(MODAL_FLAGS) >= 60
    assert {"ar_checker", "ap_checker", "om_manager", "bank_downloader"} <= set(AGENTS)


# ── (a) every wrapper derives its flags; none keeps a hand-written whitelist ──

@pytest.mark.parametrize("key", AGENTS)
def test_build_args_is_derived_not_whitelisted(key):
    src = inspect.getsource(sys.modules[_wrapper_class(key).__module__])
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "build_args")
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert any(c.func.attr == "forward_known_flags" for c in calls), \
        f"{key}: build_args does not use BaseAgent.forward_known_flags"
    whitelisted = [c for c in calls if c.func.attr == "get" and c.args
                   and isinstance(c.args[0], ast.Constant) and str(c.args[0].value).startswith("--")]
    assert not whitelisted, \
        f"{key}: build_args still reads params.get('--flag') — a hand-written whitelist"


def test_the_old_verbatim_helper_is_gone():
    """``_params_to_args`` emitted ``--dry_run`` / ``--path`` (argparse exit 2)."""
    assert not hasattr(BaseAgent, "_params_to_args")


# ── (b) every Run-modal flag reaches the script on the CLOUD path ─────────────

@pytest.mark.parametrize("key,flag", MODAL_FLAGS, ids=lambda v: v if isinstance(v, str) else v["name"])
def test_script_defines_the_modal_flag_with_a_compatible_shape(key, flag):
    cli = "--" + flag["name"].replace("_", "-")
    by_opt = {o: f for f in script_flags(_modal_script(key)) for o in f.opts}
    assert cli in by_opt, (
        f"{key}: the Run modal offers {cli} but {AGENT_RUN_CONFIGS[key]['script']} "
        "does not define it — fix the MODAL (remove it) or the script, never both ignored")
    spec = by_opt[cli]
    if flag["type"] == "bool":
        assert spec.is_bool, (f"{key}: modal says bool but the script's {cli} takes a value "
                              f"(type={spec.type_name}) — change the modal type")
    else:
        assert not spec.is_bool, f"{key}: modal says {flag['type']} but {cli} is on/off in the script"
    if flag["type"] == "int":
        assert spec.type_name == "int", f"{key}: modal int vs script type={spec.type_name}"


@pytest.mark.parametrize("key,flag", MODAL_FLAGS, ids=lambda v: v if isinstance(v, str) else v["name"])
def test_build_args_emits_every_modal_flag(key, flag):
    """The cloud path: ``office_manager.py run <agent> --flag [value]`` ->
    params -> resolved_args. Checked for the three spellings callers use."""
    cli = "--" + flag["name"].replace("_", "-")
    accepted = {cli}
    for alt in BaseAgent.FLAG_ALIASES.get(norm(cli), ()):
        accepted.add("--" + alt)
    agent = _agent(key)
    value = _sample(flag, key)
    for spelling in (cli, flag["name"], "--" + flag["name"]):
        argv = agent.resolved_args({spelling: value})
        assert accepted & set(argv), (
            f"{key}: {{{spelling!r}: {value!r}}} -> {argv} — the flag was dropped on the "
            "cloud path")
        if value is not True:
            tok = next(a for a in argv if a in accepted)
            assert argv[argv.index(tok) + 1] == value


@pytest.mark.parametrize("key", AGENTS)
def test_everything_emitted_is_defined_by_the_target_script(key):
    """Reverse direction: whatever build_args emits must exist in the argparse
    of the script it targets (om_manager picks a sub-step script)."""
    agent = _agent(key)
    for flag in AGENT_RUN_CONFIGS[key]["flags"]:
        argv = agent.resolved_args({flag["name"]: _sample(flag, key)})
        known = long_options(agent._resolve_script())
        emitted = {a for a in argv if a.startswith("--")}
        assert emitted <= known, (key, sorted(emitted - known))


def test_modal_flags_in_a_mutually_exclusive_group_default_to_blank():
    """ar_checker's modal sent ``--months 3`` on every run, so ``year`` plus
    the default exited 2 locally (``--months``/``--year`` are one group)."""
    from dashboard.state import _flags_to_cli_args
    checked = 0
    for key in AGENTS:
        specs = {o: f for f in script_flags(_modal_script(key)) for o in f.opts}
        for flag in AGENT_RUN_CONFIGS[key]["flags"]:
            spec = specs.get("--" + flag["name"].replace("_", "-"))
            if spec is not None and spec.group:
                checked += 1
                assert flag.get("default") in ("", None, False), (key, flag["name"])
                assert "--" + flag["name"].replace("_", "-") not in _flags_to_cli_args(key, {})
    assert checked >= 2


# ── ap_checker: the cases the replaced file pinned, plus the confirmed gaps ───

class TestConfirmedMismatches:
    def test_ap_no_summary_and_no_email_alias(self):
        a = _agent("ap_checker")
        assert a.build_args({"--no-summary": True}) == ["--no-summary"]
        assert a.build_args({"--no-email": True}) == ["--no-summary"]
        assert a.build_args({"--no-email": True, "--no-summary": True}) == ["--no-summary"]

    def test_ap_reparse_invoice_carries_an_int(self):
        a = _agent("ap_checker")
        assert a.build_args({"--reparse-invoice": 231}) == ["--reparse-invoice", "231"]
        with pytest.raises(InvalidParams):
            a.build_args({"--reparse-invoice": "abc"})
        with pytest.raises(InvalidParams):
            a.build_args({"--reparse-invoice": True})   # bare flag, no id

    def test_ap_open_list_vendors_config(self):
        a = _agent("ap_checker")
        assert a.build_args({"open": True, "list_vendors": True, "config": "x.json"}) == \
            ["--open", "--list-vendors", "--config", "x.json"]

    def test_ap_historical_paid_days_is_validated(self):
        a = _agent("ap_checker")
        assert a.build_args({"--historical-paid-days": "60"}) == ["--historical-paid-days", "60"]

    def test_ar_year_beats_months_and_the_config_default(self):
        a = _agent("ar_checker")
        assert a.build_args({"--months": "3", "--year": "2025"}) == ["--year", "2025"]
        assert a.build_args({"--year": "2025"}) == ["--year", "2025"]
        assert a.build_args({}) == ["--months", "3"]
        assert a.build_args({"--months": "6"}) == ["--months", "6"]

    def test_ar_previously_dropped_flags(self):
        argv = _agent("ar_checker").build_args({
            "bank_only": True, "ppa_only": True, "qbo_only": True, "match_only": True,
            "list_accounts": True, "use_pdf_bank": True, "output": "r.xlsx"})
        assert argv == ["--months", "3", "--bank-only", "--ppa-only", "--qbo-only",
                        "--match-only", "--list-accounts", "--use-pdf-bank",
                        "--output", "r.xlsx"]

    def test_year_accepts_several_years(self):
        """``--year`` is ``nargs='+'``: one argv element ``"2025 2026"`` would be
        rejected as a non-int."""
        assert _agent("ar_checker").build_args({"--year": "2025 2026"}) == \
            ["--year", "2025", "2026"]

    def test_om_no_email_and_output(self):
        assert "--no-email" in _agent("om_manager").build_args({"--no-email": True})
        w = _agent("om_weekly").build_args({"no_email": True, "output": "x.xlsx"})
        assert w == ["--no-email", "--output", "x.xlsx"]

    def test_om_manager_routes_and_forwards_the_routed_scripts_flags(self):
        a = _agent("om_manager")
        assert a.build_args({"--weekly-report": True, "--skip-qbo": True}) == ["--skip-qbo"]
        assert a._resolve_script().name == "run-weekly-report.py"
        assert a.build_args({"--dispatch-incident": "32,33"}) == ["--dispatch-incident", "32,33"]
        assert a._resolve_script().name == "3-dispatch.py"
        assert a.build_args({"--vendor-correspondence": True, "--days": "365"}) == ["--days", "365"]
        assert a._resolve_script().name == "7-vendor-correspondence.py"
        assert a.build_args({"--step": "2"}) == ["--step", "2"]
        assert a._resolve_script().name == "run-om-manager.py"

    def test_bank_downloader_dates_account_staging(self):
        argv = _agent("bank_downloader").build_args({
            "start_date": "01-2026", "end_date": "03-2026", "--account": "1234",
            "--staging": "Stage", "bank": "bank_2"})
        assert argv == ["--start-date", "01-2026", "--end-date", "03-2026",
                        "--account", "1234", "--staging", "Stage", "--bank", "bank_2"]

    def test_bank_downloader_month_maps_and_validates(self):
        a = _agent("bank_downloader")
        assert a.build_args({"--month": "2026-07"}) == ["--start-date", "07-2026"]
        with pytest.raises(InvalidParams):
            a.build_args({"--month": "07-2026"})

    def test_cash_management_manual(self):
        assert _agent("cash_management").build_args({"--manual": True}) == ["--manual"]

    def test_file_renamer_folder_spellings(self):
        a = _agent("file_renamer")
        for k in ("folder", "path", "--folder", "--path"):
            assert a.build_args({k: "Stage"}) == ["Stage"], k
        assert a.resolved_args({"--dry_run": True, "path": "S"}) == ["--dry-run", "S"]

    def test_underscore_spellings_become_dashes(self):
        """The old verbatim helper emitted ``--dry_run`` / ``--path``."""
        argv = _agent("pm_scheduler").resolved_args({"dry_run": True, "check_only": True})
        assert sorted(argv) == ["--check-only", "--dry-run"]

    def test_false_strings_are_not_flags(self):
        assert _agent("cash_management").build_args({"--send": "false", "--manual": "0"}) == []


def test_a_flag_the_script_lacks_refuses_the_run():
    """It used to be dropped with a [WARN] and the run went ahead live — so an
    unsupported safety flag (--no-email) produced a full run that emailed."""
    with pytest.raises(InvalidParams, match="--no-such-flag"):
        _agent("cash_management").build_args({"--no-such-flag": True, "--send": True})
    # an UNSET unknown flag asks for nothing and is not an error
    assert _agent("cash_management").build_args(
        {"--no-such-flag": False, "--send": True}) == ["--send"]


def test_mutually_exclusive_flags_from_one_group_raise():
    with pytest.raises(InvalidParams):
        _agent("bank_downloader").build_args({"download_only": True, "rename_only": True})


def test_unreadable_script_falls_back_to_normalised_verbatim(tmp_path):
    class A(BaseAgent):
        key, name = "x", "X"

        def build_args(self, params):
            return self.forward_known_flags(params)

    a = A({"project_path": str(tmp_path), "script": "missing.py"})
    assert a.build_args({"--months": "3", "dry_run": True, "off": False}) == \
        ["--months", "3", "--dry-run"]


# ── (c) a script that defines --dry-run must act on it ────────────────────────

_LOG_ROOTS = {"print", "logger", "logging", "log", "LOG", "structlog", "warnings"}


def _is_log_call(n) -> bool:
    if not isinstance(n, ast.Call):
        return False
    f = n.func
    while isinstance(f, ast.Attribute):
        f = f.value
    return isinstance(f, ast.Name) and f.id in _LOG_ROOTS


def _only_logs(stmts) -> bool:
    """True when the statements do nothing but log/print (no early exit)."""
    for st in stmts:
        inside = {x for c in ast.walk(st) if _is_log_call(c) for x in ast.walk(c)}
        for n in ast.walk(st):
            if isinstance(n, (ast.Return, ast.Continue, ast.Break, ast.Raise)):
                return False
            if isinstance(n, ast.Call) and n not in inside:
                return False
    return True


def dry_run_is_acted_on(source: str) -> bool:
    """True when ``args.dry_run`` is read somewhere that can change behaviour:
    not inside a print/log call, and not as the test of an ``if`` whose body
    only prints (and has no else/return/continue)."""
    tree = ast.parse(source)
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Attribute) and n.attr == "dry_run"
                and isinstance(n.ctx, ast.Load)
                and isinstance(n.value, ast.Name) and n.value.id in ("args", "ns", "opts")):
            continue
        anc, p = [], n
        while p in parents:
            p = parents[p]
            anc.append(p)
        if any(_is_log_call(a) for a in anc):
            continue
        guard = next((a for a in anc if isinstance(a, (ast.If, ast.IfExp))), None)
        if isinstance(guard, ast.If) and any(n is x for x in ast.walk(guard.test)):
            if not guard.orelse and _only_logs(guard.body):
                continue
        return True
    return False


def _dry_run_scripts() -> dict:
    from agents.om_manager import _ROUTES
    out = {}
    for key, cfg in AGENT_RUN_CONFIGS.items():
        p = ROOT / cfg["script"]
        if "--dry-run" in long_options(p):
            out[cfg["script"]] = p
    om = ROOT / "modules" / "om-manager" / "scripts"
    for _r, script, _d in _ROUTES:
        if "--dry-run" in long_options(om / script):
            out[f"modules/om-manager/scripts/{script}"] = om / script
    return out


DRY_RUN_SCRIPTS = _dry_run_scripts()


def test_dry_run_scripts_were_found():
    assert len(DRY_RUN_SCRIPTS) >= 20, sorted(DRY_RUN_SCRIPTS)


@pytest.mark.parametrize("rel", sorted(DRY_RUN_SCRIPTS))
def test_a_script_that_defines_dry_run_acts_on_it(rel):
    """Accepting ``--dry-run`` and ignoring it is the defect: the operator
    ticks "Preview only" and the agent writes anyway."""
    assert dry_run_is_acted_on(DRY_RUN_SCRIPTS[rel].read_text(encoding="utf-8")), (
        f"{rel} defines --dry-run but never reads args.dry_run outside a print/log call "
        "— implement it or remove the flag AND the modal checkbox")


class TestTheDryRunCheckerItself:
    def test_a_print_only_script_fails(self):
        src = ("import argparse\np=argparse.ArgumentParser();p.add_argument('--dry-run',"
               "action='store_true');args=p.parse_args()\n"
               "print('dry run?', args.dry_run)\n"
               "if args.dry_run:\n    print('would write')\n")
        assert not dry_run_is_acted_on(src)

    def test_a_guarded_write_passes(self):
        assert dry_run_is_acted_on("if args.dry_run:\n    print('x')\n    raise SystemExit(0)\n")
        assert dry_run_is_acted_on("run(dry_run=args.dry_run)\n")
        assert dry_run_is_acted_on("if args.dry_run:\n    print('x')\nelse:\n    write()\n")
