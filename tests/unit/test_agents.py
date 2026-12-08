"""
Unit tests for agents/ — BaseAgent, AgentResult, and each agent's build_args().
No subprocess execution; all tests are pure argument-building logic.
"""
import sys
import pytest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

from agents.base_agent import AgentResult
from agents.ar_checker import ARCheckerAgent
from agents.om_manager import OMManagerAgent
from agents.file_renamer import FileRenamerAgent
from agents.ap_checker import APCheckerAgent
from agents.ppa_invoicing import PPAInvoicingAgent
from agents.cash_management import CashManagementAgent
from agents.bank_downloader import BankDownloaderAgent


# ── Shared config factory ─────────────────────────────────────────────────────

def _cfg(key: str, script: str = "scripts/run.py", extra: dict = None) -> dict:
    cfg = {
        "name": key.replace("_", " ").title(),
        "project_path": str(ROOT / "modules" / key.replace("_", "-")),
        "script": script,
        "default_args": [],
    }
    if extra:
        cfg.update(extra)
    return cfg


# ── AgentResult ───────────────────────────────────────────────────────────────

class TestAgentResult:
    def test_succeeded_true_on_zero_rc(self):
        r = AgentResult("ar_checker", "AR Checker", 0, "stdout", "", 1.5, [])
        assert r.succeeded is True

    def test_succeeded_false_on_nonzero_rc(self):
        r = AgentResult("ar_checker", "AR Checker", 1, "", "err", 0.5, [])
        assert r.succeeded is False

    def test_repr_includes_key_and_status(self):
        r = AgentResult("ar_checker", "AR Checker", 0, "", "", 2.0, [])
        s = repr(r)
        assert "ar_checker" in s
        assert "OK" in s

    def test_repr_failed_shows_rc(self):
        r = AgentResult("ap_checker", "AP", 2, "", "", 0.1, [])
        assert "FAILED" in repr(r)


# ── ARCheckerAgent.build_args ─────────────────────────────────────────────────

class TestARCheckerBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("ar_checker", extra={"default_args": ["--months", "3"]})
        return ARCheckerAgent(cfg)

    def test_default_args_preserved(self, agent):
        args = agent.build_args({})
        assert "--months" in args
        assert "3" in args

    def test_months_override(self, agent):
        args = agent.build_args({"--months": "6"})
        idx = args.index("--months")
        assert args[idx + 1] == "6"

    def test_year_replaces_months(self, agent):
        args = agent.build_args({"--year": "2025"})
        assert "--year" in args
        assert "2025" in args

    def test_llc_filter_appended(self, agent):
        args = agent.build_args({"--llc": "Entity 1 LLC"})
        assert "--llc" in args
        assert "Entity 1 LLC" in args

    def test_rescan_flag(self, agent):
        args = agent.build_args({"--rescan": True})
        assert "--rescan" in args

    def test_no_email_flag(self, agent):
        args = agent.build_args({"--no-email": True})
        assert "--no-email" in args

    def test_draft_flag(self, agent):
        args = agent.build_args({"--draft": True})
        assert "--draft" in args

    def test_report_only_flag(self, agent):
        args = agent.build_args({"--report-only": True})
        assert "--report-only" in args

    def test_empty_params_returns_defaults(self, agent):
        args = agent.build_args({})
        assert isinstance(args, list)
        assert len(args) >= 2


# ── OMManagerAgent.build_args ─────────────────────────────────────────────────

class TestOMManagerBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("om_manager", script="scripts/run-om-manager.py")
        return OMManagerAgent(cfg)

    def test_default_pipeline_args_empty(self, agent):
        args = agent.build_args({})
        assert isinstance(args, list)

    def test_weekly_report_switches_script(self, agent):
        args = agent.build_args({"--weekly-report": True})
        assert agent._script_override is not None
        assert "run-weekly-report" in str(agent._script_override)

    def test_weekly_report_dry_run(self, agent):
        args = agent.build_args({"--weekly-report": True, "--dry-run": True})
        assert "--dry-run" in args

    def test_weekly_report_send_flag(self, agent):
        args = agent.build_args({"--weekly-report": True, "--send": True})
        assert "--send" in args

    def test_dispatch_incident_switches_script(self, agent):
        args = agent.build_args({"--dispatch-incident": "42"})
        assert "--dispatch-incident" in args
        assert "42" in args
        assert "3-dispatch" in str(agent._script_override)

    def test_dispatch_incident_dry_run(self, agent):
        args = agent.build_args({"--dispatch-incident": "42", "--dry-run": True})
        assert "--dry-run" in args

    def test_step_flag(self, agent):
        args = agent.build_args({"--step": "2"})
        assert "--step" in args
        assert "2" in args

    def test_monitor_threads_switches_script(self, agent):
        args = agent.build_args({"--monitor-threads": True})
        assert "4-monitor-threads" in str(agent._script_override)


# ── FileRenamerAgent.build_args ───────────────────────────────────────────────

class TestFileRenamerBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("file_renamer", script="rename-workflow.py")
        return FileRenamerAgent(cfg)

    def test_empty_params_returns_empty(self, agent):
        args = agent.build_args({})
        assert args == []

    def test_folder_param_passed(self, agent):
        args = agent.build_args({"folder": "Invoices"})
        assert "Invoices" in args

    def test_path_param_alias(self, agent):
        args = agent.build_args({"path": "PDFs"})
        assert "PDFs" in args

    def test_dry_run_flag_snake_case(self, agent):
        args = agent.build_args({"dry_run": True})
        assert "--dry-run" in args

    def test_dry_run_flag_double_dash(self, agent):
        args = agent.build_args({"--dry-run": True})
        assert "--dry-run" in args

    def test_validate_environment_missing_pdfplumber(self, agent):
        with patch("importlib.import_module", side_effect=ImportError("no module")):
            ok, msg = agent.validate_environment()
            assert ok is False
            assert "pdfplumber" in msg


# ── APCheckerAgent.build_args ─────────────────────────────────────────────────

class TestAPCheckerBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("ap_checker", script="scripts/run-ap-checker.py")
        return APCheckerAgent(cfg)

    def test_returns_list(self, agent):
        assert isinstance(agent.build_args({}), list)


# ── PPAInvoicingAgent.build_args ──────────────────────────────────────────────

class TestPPAInvoicingBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("ppa_invoicing", script="scripts/run-invoicing.py")
        return PPAInvoicingAgent(cfg)

    def test_returns_list(self, agent):
        assert isinstance(agent.build_args({}), list)


# ── CashManagementAgent.build_args ────────────────────────────────────────────

class TestCashManagementBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("cash_management", script="scripts/run-cash-management.py")
        return CashManagementAgent(cfg)

    def test_returns_list(self, agent):
        assert isinstance(agent.build_args({}), list)


# ── BankDownloaderAgent.build_args ────────────────────────────────────────────

class TestBankDownloaderBuildArgs:
    @pytest.fixture()
    def agent(self):
        cfg = _cfg("bank_downloader", script="scripts/run-monthly.py")
        return BankDownloaderAgent(cfg)

    def test_returns_list(self, agent):
        assert isinstance(agent.build_args({}), list)


# ── BaseAgent.validate_environment ───────────────────────────────────────────

class TestBaseAgentValidation:
    def test_missing_project_path_fails(self, tmp_path):
        cfg = {
            "name": "Test",
            "project_path": str(tmp_path / "nonexistent"),
            "script": "run.py",
            "default_args": [],
        }
        agent = ARCheckerAgent(cfg)
        ok, msg = agent.validate_environment()
        assert ok is False
        assert "not found" in msg

    def test_missing_script_fails(self, tmp_path):
        (tmp_path / "project").mkdir()
        cfg = {
            "name": "Test",
            "project_path": str(tmp_path / "project"),
            "script": "missing_script.py",
            "default_args": [],
        }
        agent = ARCheckerAgent(cfg)
        ok, msg = agent.validate_environment()
        assert ok is False
        assert "Script not found" in msg

    def test_valid_project_and_script_passes(self, tmp_path):
        proj = tmp_path / "project"
        proj.mkdir()
        (proj / "run.py").write_text("# script")
        cfg = {
            "name": "Test",
            "project_path": str(proj),
            "script": "run.py",
            "default_args": [],
        }
        agent = ARCheckerAgent(cfg)
        ok, msg = agent.validate_environment()
        assert ok is True


# ── plan (executes nothing) vs dry run (runs the agent) ──────────────────────
#
# These were one flag until 2026-09-10, which is what made the dashboard's
# "Dry run" checkbox a silent no-op on the cloud path. The pair below is the
# whole distinction; see tests/unit/test_dry_run_flag_parity.py for the
# derived per-agent checks.

class TestBaseAgentPlanVsDryRun:
    @staticmethod
    def _agent(tmp_path, body):
        proj = tmp_path / "project"
        proj.mkdir()
        (proj / "run.py").write_text(body)
        return ARCheckerAgent({
            "name": "Test", "project_path": str(proj),
            "script": "run.py", "default_args": [],
        }), proj / "run.py"

    def test_plan_returns_success_without_executing(self, tmp_path):
        agent, script = self._agent(tmp_path, "import sys; sys.exit(1)")
        result = agent._run_script(script, [], plan=True)
        assert result.succeeded is True
        assert "[PLAN]" in result.stdout

    def test_dry_run_actually_executes_the_script(self, tmp_path):
        """The regression this whole split exists for.

        A dry run must REACH the agent — it is the script that knows how to
        return before its writes. Reporting rc=0 without running is not a
        preview, it is a no-op wearing one's clothes.
        """
        agent, _ = self._agent(
            tmp_path,
            "import sys\n"
            "print('RAN with', sys.argv[1:])\n"
        )
        result = agent.run(params={"--dry-run": True})
        assert result.succeeded is True
        assert "RAN with ['--dry-run']" in result.stdout, result.stdout

    def test_dry_run_flag_survives_a_wrapper_that_ignores_it(self, tmp_path):
        """build_args is a per-agent whitelist and 17 of 21 dropped this flag.
        BaseAgent appends it, so a wrapper cannot silently turn a preview into
        a real run."""
        agent, _ = self._agent(tmp_path, "import sys; print('ARGV', sys.argv[1:])")
        agent.build_args = lambda params: []          # a wrapper that drops it
        result = agent.run(params={"dry_run": True})
        assert "ARGV ['--dry-run']" in result.stdout, result.stdout
