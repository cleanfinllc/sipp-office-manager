"""WS2 — the recorded result of a run must be true.

Each class pins one item of docs/internal/AGENT_HARDENING_PLAN.md WS2. Fixtures use the
shapes the real system produces (an infra_check RED run exits 2 and prints the
convention note; Cloud Run job timeouts come from the real Pulumi program).
"""
from __future__ import annotations

import ast
import os
import re
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]

INFRA_CHECK_RED_STDOUT = textwrap.dedent("""\
    infra_check: RED  (2 failing)
      FAIL cloud_sql_finance: connection refused
    Exit code 2 — a CRITICAL check is down (YELLOW exits 0 by design)
""")


# ── fakes ────────────────────────────────────────────────────────────────────

class _History:
    def __init__(self):
        self.reviews = []
        self.finished = []
        self.started = []

    def update_review(self, run_id, review):
        self.reviews.append((run_id, review))

    def start_run(self, *a, **kw):
        self.started.append((a, kw))
        return len(self.started)

    def finish_run(self, *a, **kw):
        self.finished.append((a, kw))


class _LLM:
    def __init__(self, reply):
        self.reply = reply
        self._last_review_audit = None

    def is_available(self):
        return True

    def review_output(self, text):
        return self.reply


def _review(agent_key, rc, llm_reply, stdout=""):
    from core.supervisor import Supervisor
    hist = _History()
    sup = Supervisor(_LLM(llm_reply), hist)
    return sup.review(1, agent_key, agent_key, stdout, "", rc, 3.0), hist


# ── 1. exit code bounds the verdict (D4) ─────────────────────────────────────

class TestVerdictIsBoundedByExitCode:
    def test_red_infra_check_is_never_stored_as_success(self):
        review, hist = _review("infra_check", 2, {"approved": True, "notes": "fine"},
                               INFRA_CHECK_RED_STDOUT)
        assert review["status"] != "success"
        assert review["approved"] is False
        assert hist.reviews[-1][1]["status"] != "success"

    def test_crash_exit_one_is_failure_for_every_derived_agent(self):
        from core.exit_contract import AGENT_EXIT_CONTRACTS
        from agents import AGENT_CLASSES
        for key in sorted(set(AGENT_CLASSES) | set(AGENT_EXIT_CONTRACTS)):
            review, _ = _review(key, 1, {"approved": True, "notes": "looks good"})
            assert review["status"] == "failure", key
            assert review["risk_level"] == "high", key

    def test_yellow_contract_code_is_warning_not_success(self):
        review, _ = _review("ppa_invoicing", 2, {"approved": True, "notes": "ok"})
        assert review["status"] == "warning"

    def test_clean_exit_is_left_alone(self):
        review, _ = _review("infra_check", 0, {"approved": True, "notes": "ok"})
        assert review["status"] == "success" and review["approved"] is True

    @pytest.mark.parametrize("reply", [{}, [], "approved", None,
                                       {"notes": "no verdict key"}])
    def test_reply_without_approved_falls_through_to_the_rule_engine(self, reply):
        review, _ = _review("ar_checker", 0, reply)
        assert review["reviewed_by"].startswith("rule_engine")
        # the old behaviour stored an LLM-sourced "failure" for a clean run
        assert review["status"] == "success"


class TestRuleEngineDeficitParsing:
    """Real all-clear lines from cash management must not read as a deficit."""

    @pytest.mark.parametrize("line", [
        "No shortfall projected for any entity",
        "No cash deficit this month",
        "Deficit: $0.00",
        "0 deficits found",
        "Shortfall: none",
    ])
    def test_all_clear_lines_are_not_a_deficit(self, line):
        from core.supervisor import Supervisor
        r = Supervisor(None, _History())._rule_based_review(
            "cash_management", "Cash", line + "\n", "", 0, 5.0)
        assert r["risk_level"] != "high", line
        assert not any("deficit" in f.lower() for f in r["key_findings"]), line

    @pytest.mark.parametrize("line", [
        "Shortfall of $12,400.00 for Entity 3 in March",
        "Projected deficit: $3,100",
        "2 entities with a shortfall",
    ])
    def test_a_real_deficit_still_raises_risk(self, line):
        from core.supervisor import Supervisor
        r = Supervisor(None, _History())._rule_based_review(
            "cash_management", "Cash", line + "\n", "", 0, 5.0)
        assert r["risk_level"] == "high", line


# ── 9. log checker anchoring ─────────────────────────────────────────────────

class TestLogCheckerAnchoring:
    def _check(self, agent, stdout):
        from core.log_checker import LogChecker
        return LogChecker(None).check(stdout, "", agent, 0)

    def test_error_line_naming_row_counts_is_no_longer_exempt(self):
        res = self._check("ap_checker", "ERROR: failed to insert 45 rows into invoices\n")
        assert res.error_count == 1

    def test_literal_zero_error_count_is_still_exempt(self):
        res = self._check("ap_checker", "Summary: 0 ERROR invoices\n")
        assert res.error_count == 0

    def test_ten_error_is_not_zero_error(self):
        res = self._check("ap_checker", "Summary: 10 ERROR invoices\n")
        assert res.error_count == 1

    def test_ten_dispatch_is_not_the_zero_dispatch_suppression(self):
        res = self._check("om_manager", "10 dispatch drafts ERROR: smtp refused\n")
        assert res.error_count == 1

    def test_zero_dispatch_suppression_still_works(self):
        res = self._check("om_manager", "0 dispatch needed today\n")
        assert res.bugs == [] and res.suppressed_patterns

    def test_every_zero_count_suppression_is_anchored(self):
        from core.log_checker import _AGENT_SUPPRESSIONS
        for agent, pats in _AGENT_SUPPRESSIONS.items():
            for p in pats:
                if p.pattern.startswith("0 "):
                    pytest.fail(f"{agent}: unanchored count suppression {p.pattern!r}")


# ── 10 / D4. exit_contract is the single source ──────────────────────────────

class TestExitContract:
    def test_infra_check_red_is_exit_two_like_the_script(self):
        from core.exit_contract import contract_for
        ec = contract_for("infra_check")
        assert ec.colour(2) == "red" and ec.colour(0) == "green"
        # derive the script's real codes instead of trusting a literal here
        script = (ROOT / "modules/infra-check/scripts/run-infra-check.py").read_text()
        m = re.search(r"^EXIT_CODE\s*=\s*(\{.*\})", script, re.M)
        codes = ast.literal_eval(m.group(1))
        for colour in ("green", "yellow", "red"):
            assert ec.colour(codes[colour]) == ("red" if colour == "red" else "green"), colour

    def test_supervisor_reads_the_contract(self):
        import core.supervisor as sup
        assert "contract_for" in Path(sup.__file__).read_text()


# ── 2. monthly --dry-run / exit code ─────────────────────────────────────────

class _FakeAgent:
    def __init__(self, key, rc=0):
        self.key, self.name, self.rc = key, key, rc
        self.calls = []
        self.script_path = Path("/nonexistent.py")

    def run(self, params=None, plan=False, timeout=None):
        self.calls.append((params, plan))
        return SimpleNamespace(returncode=self.rc, stdout="out", stderr="",
                               duration_seconds=1.0, succeeded=self.rc == 0)

    def resolved_args(self, params):
        return ["--dry-run"] if params.get("--dry-run") else []


class _Router:
    def get_monthly_workflow(self):
        return [{"step": i, "agent": k, "description": k, "when": "1st"}
                for i, k in enumerate(("ppa_invoicing", "ar_checker", "cash_management"), 1)]


class _Sup:
    def __init__(self, explode=False):
        self.explode = explode

    def review(self, run_id, agent_key, agent_name, stdout, stderr, rc, dur):
        if self.explode:
            raise RuntimeError("llm down")
        return {"status": "success" if rc == 0 else "failure", "headline": "h",
                "risk_level": "low", "key_findings": [], "action_items": [],
                "full_summary": ""}

    def can_proceed(self, review, nxt):
        return True, ""

    def format_review_for_console(self, review):
        return str(review["status"])

    def _save_review(self, run_id, review):
        pass


def _monthly(monkeypatch, agents, args, sup=None):
    import office_manager
    hist = _History()
    monkeypatch.setattr(office_manager, "build_components",
                        lambda cfg: (None, _Router(), sup or _Sup(), hist, agents))
    return office_manager.cmd_monthly(args, {}), hist


class TestMonthlyWorkflow:
    def _agents(self, rcs=(0, 0, 0)):
        return {k: _FakeAgent(k, rc) for k, rc in
                zip(("ppa_invoicing", "ar_checker", "cash_management"), rcs)}

    def test_dry_run_reaches_every_agent(self, monkeypatch):
        agents = self._agents()
        _monthly(monkeypatch, agents, SimpleNamespace(dry_run=True, plan=False))
        for a in agents.values():
            params, plan = a.calls[0]
            assert params == {"--dry-run": True} and plan is False

    def test_without_dry_run_nothing_is_added(self, monkeypatch):
        agents = self._agents()
        _monthly(monkeypatch, agents, SimpleNamespace(dry_run=False, plan=False))
        assert all(a.calls[0][0] == {} for a in agents.values())

    def test_first_failing_step_exit_code_is_returned(self, monkeypatch):
        agents = self._agents((0, 3, 1))
        rc, _ = _monthly(monkeypatch, agents, SimpleNamespace(dry_run=False, plan=False))
        assert rc == 3

    def test_clean_run_returns_zero(self, monkeypatch):
        rc, _ = _monthly(monkeypatch, self._agents(),
                         SimpleNamespace(dry_run=False, plan=False))
        assert rc == 0

    def test_a_crashing_supervisor_does_not_abort_the_workflow(self, monkeypatch):
        agents = self._agents((0, 2, 0))
        rc, _ = _monthly(monkeypatch, agents, SimpleNamespace(dry_run=False, plan=False),
                         sup=_Sup(explode=True))
        assert all(a.calls for a in agents.values()) and rc == 2

    def test_parser_defines_plan_and_dry_run(self):
        src = (ROOT / "office_manager.py").read_text()
        block = src[src.index('p_monthly = sub.add_parser'):]
        block = block[:block.index("# models")]
        assert '"--plan"' in block and '"--dry-run"' in block


# ── 3. timeout margin + SIGTERM ──────────────────────────────────────────────

def _infra_job_timeouts() -> dict:
    tree = ast.parse((ROOT / "infra" / "gcp" / "__main__.py").read_text())
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in (
                "_JOB_RESOURCES", "_JOB_RESOURCE_DEFAULT"):
            val = ast.literal_eval(node.value)
            if isinstance(val, dict):
                out.update({k: v[2] for k, v in val.items()})
            else:
                out["<default>"] = val[2]
    return out


class TestAgentTimeoutMargin:
    def test_every_job_timeout_exceeds_the_agent_timeout_it_would_use(self):
        from core.proc import AGENT_TIMEOUT_ENV, agent_timeout, agent_timeout_for_job
        timeouts = _infra_job_timeouts()
        assert "<default>" in timeouts and len(timeouts) > 3
        for job, t in timeouts.items():
            injected = {AGENT_TIMEOUT_ENV: str(agent_timeout_for_job(t))}
            assert agent_timeout(environ=injected) <= t - 120, job

    def test_the_old_fixed_hour_would_have_lost_the_race(self):
        """Why this exists: 3600s agent vs 1800s job (the default)."""
        assert min(_infra_job_timeouts().values()) < 3600

    def test_infra_injects_the_variable_derived_from_the_job_timeout(self):
        src = (ROOT / "infra" / "gcp" / "__main__.py").read_text()
        assert "name=AGENT_TIMEOUT_ENV, value=str(agent_timeout_for_job(_timeout))" in \
            " ".join(src.split())

    def test_agent_timeout_reads_the_env_and_ignores_garbage(self):
        from core.proc import agent_timeout
        assert agent_timeout(environ={"SIPP_AGENT_TIMEOUT": "1680"}) == 1680
        for bad in ("", "abc", "-5", "0"):
            assert agent_timeout(environ={"SIPP_AGENT_TIMEOUT": bad}) == 3600

    def test_base_agent_default_timeout_comes_from_the_env(self):
        import inspect
        from agents.base_agent import BaseAgent
        assert inspect.signature(BaseAgent.run).parameters["timeout"].default is None
        assert "agent_timeout()" in inspect.getsource(BaseAgent._run_script)


class TestSigtermHandler:
    def test_records_the_run_kills_children_and_exits_143(self):
        from core.proc import make_sigterm_handler
        hist = _History()
        exits = []
        h = make_sigterm_handler(hist, 77, started_at=1000.0,
                                 exit_fn=exits.append, now=lambda: 1900.0)
        with mock.patch("core.proc.kill_all_live") as kill:
            h(signal.SIGTERM, None)
        kill.assert_called_once()
        _, kw = hist.finished[0]
        assert kw["run_id"] == 77 and kw["returncode"] == -15
        assert "SIGTERM" in kw["stderr"] and kw["duration_secs"] == 900.0
        assert exits == [143]

    def test_a_failing_history_still_exits(self):
        from core.proc import make_sigterm_handler

        class Broken(_History):
            def finish_run(self, *a, **k):
                raise RuntimeError("db down")
        exits = []
        make_sigterm_handler(Broken(), 1, 0.0, exit_fn=exits.append)(signal.SIGTERM, None)
        assert exits == [143]

    def test_cmd_run_installs_and_restores_the_handler(self):
        src = (ROOT / "office_manager.py").read_text()
        assert "signal.signal(\n            signal.SIGTERM, make_sigterm_handler(" in src
        assert "signal.signal(signal.SIGTERM, prev_handler)" in src


class TestReaper:
    def _history(self, tmp_path):
        from core.run_history import RunHistory
        db = tmp_path / "runs.db"
        c = sqlite3.connect(db)
        c.execute("""CREATE TABLE runs (id INTEGER PRIMARY KEY, agent_key TEXT,
                     started_at TEXT, status TEXT, finished_at TEXT, returncode INT,
                     stderr_tail TEXT, args TEXT)""")
        c.commit()
        c.close()
        h = RunHistory()

        def _connect():
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            return conn
        h._connect = _connect
        return h, _connect

    def _seed(self, connect, agent, age_secs, status="running"):
        from datetime import datetime, timedelta
        c = connect()
        c.execute("INSERT INTO runs (agent_key, started_at, status) VALUES (?,?,?)",
                  (agent, (datetime.now() - timedelta(seconds=age_secs)).isoformat(), status))
        c.commit()
        c.close()

    def test_timer_reap_closes_a_platform_killed_run_after_one_job_window(self, tmp_path):
        from core.run_history import ORPHAN_REAP_AGE_SECS
        h, connect = self._history(tmp_path)
        self._seed(connect, "infra_check", ORPHAN_REAP_AGE_SECS + 60)
        # ... and leaves a live one alone
        self._seed(connect, "ar_checker", 600)
        # sqlite has no RETURNING before 3.35 on some builds; skip if absent
        try:
            n = h.reap_stale_runs()
        except sqlite3.OperationalError:
            pytest.skip("sqlite without UPDATE..RETURNING")
        assert n == 1
        c = connect()
        rows = {r["agent_key"]: r["status"] for r in c.execute("SELECT * FROM runs")}
        assert rows == {"infra_check": "failure", "ar_checker": "running"}

    def test_reap_age_is_shorter_than_the_old_six_hours(self):
        from core.run_history import ORPHAN_REAP_AGE_SECS
        assert ORPHAN_REAP_AGE_SECS < 21600

    def test_start_orphan_reaper_is_idempotent_and_daemon(self):
        from core import run_history
        run_history._reaper_thread = None
        t1 = run_history.start_orphan_reaper(mock.MagicMock(), interval=3600)
        t2 = run_history.start_orphan_reaper(mock.MagicMock(), interval=3600)
        assert t1 is t2 and t1.daemon
        t1.stop_event.set()
        run_history._reaper_thread = None


# ── 4. overlap guard ─────────────────────────────────────────────────────────

class TestOverlapGuard:
    def test_running_run_respects_the_window(self, tmp_path):
        h, connect = TestReaper()._history(tmp_path)
        seed = TestReaper()._seed
        seed(connect, "ap_checker", 120)                 # in flight
        seed(connect, "om_manager", 9000)                # stranded long ago
        seed(connect, "ar_checker", 60, status="success")
        assert h.running_run("ap_checker", 3600)["agent_key"] == "ap_checker"
        assert h.running_run("om_manager", 3600) is None
        assert h.running_run("ar_checker", 3600) is None

    def _client(self, busy):
        from flask import Flask
        import dashboard.blueprints.ops as ops
        hist = mock.MagicMock()
        hist.running_run.return_value = busy
        user = mock.Mock(is_authenticated=True, is_platform_admin=True,
                         roles=frozenset({"admin"}), email="a@example.com")
        user.has_role.side_effect = lambda *r, portfolio=None: "admin" in r
        user.entitled_portfolios.return_value = None
        app = Flask(__name__)
        app.config["TESTING"] = True
        app.secret_key = "x"
        with mock.patch("core.run_history.start_orphan_reaper"):
            app.register_blueprint(ops.ops_bp)
        return app, ops, hist, user

    def test_post_returns_409_while_a_run_is_in_flight(self):
        app, ops, hist, user = self._client({"id": 4821, "agent_key": "ap_checker"})
        key = sorted(ops._RUNNABLE_AGENTS)[0]
        launched = []
        env = {"DASHBOARD_REQUIRE_AUTH": "0"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ops, "_run_history", hist), \
                mock.patch.object(ops, "_stream_local", lambda *a: launched.append(a) or iter(())), \
                mock.patch.object(ops, "_trigger_cloud_run_job",
                                  lambda *a: launched.append(a) or {}), \
                mock.patch.object(ops, "write_audit_event"):
            r = app.test_client().post(f"/api/execute/{key}", json={"flags": {}})
        assert r.status_code == 409
        assert r.get_json()["run_id"] == 4821
        assert launched == []

    def test_force_overrides_the_guard(self):
        app, ops, hist, user = self._client({"id": 1})
        key = sorted(ops._RUNNABLE_AGENTS)[0]
        with mock.patch.dict(os.environ, {"DASHBOARD_REQUIRE_AUTH": "0"}), \
                mock.patch.object(ops, "_run_history", hist), \
                mock.patch.object(ops, "agent_dispatch_mode", lambda: "cloud"), \
                mock.patch.object(ops, "_trigger_cloud_run_job",
                                  lambda *a: {"status": "queued"}), \
                mock.patch.object(ops, "write_audit_event"):
            r = app.test_client().post(f"/api/execute/{key}",
                                       json={"flags": {}, "force": True})
        assert r.status_code == 200
        hist.running_run.assert_not_called()

    def test_cmd_run_refuses_a_second_run_with_exit_4_and_force_overrides(self, monkeypatch):
        import office_manager
        agent = _FakeAgent("ap_checker")
        agent.name = "AP Checker"
        hist = _History()
        hist.running_run = lambda key, window: {"id": 9, "started_at": "t"}
        hist.log_routing = lambda **k: 1
        monkeypatch.setattr(office_manager, "build_components",
                            lambda cfg: (None, None, _Sup(), hist, {"ap_checker": agent}))
        monkeypatch.delenv("SIPP_DENY_AGENT_EXEC", raising=False)
        base = dict(request=["ap_checker"], extra=[], plan=False, dry_run=False,
                    yes=False)
        rc = office_manager.cmd_run(SimpleNamespace(**base, force=False), {})
        assert rc == 4 and agent.calls == [] and hist.started == []
        rc = office_manager.cmd_run(SimpleNamespace(**base, force=True), {})
        assert rc == 0 and len(agent.calls) == 1

    def test_dry_run_is_exempt_from_the_guard(self, monkeypatch):
        import office_manager
        agent = _FakeAgent("ap_checker")
        hist = _History()
        hist.running_run = lambda key, window: {"id": 9}
        monkeypatch.setattr(office_manager, "build_components",
                            lambda cfg: (None, None, _Sup(), hist, {"ap_checker": agent}))
        monkeypatch.delenv("SIPP_DENY_AGENT_EXEC", raising=False)
        args = SimpleNamespace(request=["ap_checker"], extra=["--dry-run"], plan=False,
                               dry_run=False, yes=False, force=False)
        assert office_manager.cmd_run(args, {}) == 0 and agent.calls


# ── 5. process trees ─────────────────────────────────────────────────────────

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill(0)
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process groups via /proc")
class TestProcessTree:
    CHILD = textwrap.dedent("""
        import subprocess, sys, time
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        print(p.pid, flush=True)
        time.sleep(60)
    """)

    def test_run_tree_kills_the_grandchild_on_timeout(self):
        from core.proc import run_tree
        res = run_tree([sys.executable, "-c", self.CHILD], timeout=2)
        assert res.timed_out and res.returncode == -1
        grandchild = int(res.stdout.split()[0])
        time.sleep(0.3)
        assert not _alive(grandchild), "wrapper sub-step survived the timeout"

    def test_plain_kill_would_have_left_it_alive(self):
        """Control: shows the test above can detect the defect."""
        p = subprocess.Popen([sys.executable, "-c", self.CHILD], stdout=subprocess.PIPE,
                             text=True)
        gc = int(p.stdout.readline())
        p.kill()
        p.wait()
        time.sleep(0.3)
        try:
            assert _alive(gc)
        finally:
            os.kill(gc, signal.SIGKILL)

    def test_base_agent_timeout_kills_the_tree(self, tmp_path):
        from agents.base_agent import BaseAgent
        script = tmp_path / "wrapper.py"
        script.write_text(self.CHILD)

        class A(BaseAgent):
            key, name = "x", "X"

            def build_args(self, params):
                return []

        a = A({"project_path": str(tmp_path), "script": "wrapper.py"})
        res = a.run(timeout=2)
        assert res.returncode == -1 and "TIMEOUT" in res.stderr
        gc = int(res.stdout.split()[0])
        time.sleep(0.3)
        assert not _alive(gc)

    def test_every_launch_site_uses_the_tree_helpers(self):
        for rel in ("agents/base_agent.py", "dashboard/state.py", "scheduler.py"):
            src = (ROOT / rel).read_text()
            assert "core.proc" in src, rel
        # the agent runner and the dashboard path no longer call Popen directly
        for rel in ("agents/base_agent.py", "dashboard/state.py"):
            assert "subprocess.Popen(" not in (ROOT / rel).read_text(), rel

    def test_scheduler_waits_longer_than_the_agent(self):
        from core.proc import agent_timeout, scheduler_timeout
        assert scheduler_timeout(agent_timeout(environ={})) == 3600 + 300


# ── 6. routing ───────────────────────────────────────────────────────────────

class TestRouting:
    def _agents(self):
        from core.config_loader import get_config
        return get_config("office-config")["agents"]

    def test_every_run_intent_maps_to_exactly_one_registered_agent(self):
        from core.llm_client import LLMClient
        from core.router import INTENT_TO_AGENT, Router
        agents = self._agents()
        run_intents = [i for i in LLMClient._INTENT_CATEGORIES if i.startswith("run_")]
        assert run_intents
        router = Router(None, agents)
        for intent in run_intents:
            assert intent in INTENT_TO_AGENT, f"{intent} has no explicit agent"
            got = router._intent_to_agents(intent)
            assert len(got) == 1 and got[0] in agents, intent
        assert set(INTENT_TO_AGENT) == set(run_intents), "stale entry in INTENT_TO_AGENT"

    def test_run_invoicing_reaches_ppa_invoicing(self):
        from core.router import Router
        assert Router(None, self._agents())._intent_to_agents("run_invoicing") == ["ppa_invoicing"]

    def test_llm_route_reports_mapping_confidence_not_a_constant(self):
        from core.router import Router

        class LLM:
            _last_intent_audit = None

            def __init__(self, intent):
                self.intent = intent

            def is_available(self):
                return True

            def classify_intent(self, text, history=None):
                return self.intent

            def save_routing_example(self, *a):
                pass

        agents = self._agents()
        exact = Router(LLM("run_invoicing"), agents).route("send the PPA invoices")
        none = Router(LLM("warehouse"), agents).route("rebuild it all")
        assert exact["confidence"] == 1.0 and exact["agents"] == ["ppa_invoicing"]
        assert none["confidence"] == 0.0 and none["agents"] == []
        assert exact["confidence"] != 0.9


# ── 7. _extra_params_to_dict ─────────────────────────────────────────────────

class TestExtraParams:
    @pytest.mark.parametrize("extra,booleans,expected", [
        (["--months", "3", "--rescan"], set(), {"--months": "3", "--rescan": True}),
        (["--months=6"], set(), {"--months": "6"}),
        (["--months=6", "--rescan"], set(), {"--months": "6", "--rescan": True}),
        (["--rescan", "Staging"], {"--rescan"}, {"--rescan": True, "path": "Staging"}),
        (["--rescan", "Staging"], set(), {"--rescan": "Staging"}),
        (["--note=--weird"], set(), {"--note": "--weird"}),
        (["--a", "--b"], set(), {"--a": True, "--b": True}),
        (["--path=C:/a=b"], set(), {"--path": "C:/a=b"}),
        (["Staging"], set(), {"path": "Staging"}),
        ([], set(), {}),
    ])
    def test_table(self, extra, booleans, expected):
        from office_manager import _extra_params_to_dict
        assert _extra_params_to_dict(extra, boolean_flags=frozenset(booleans)) == expected

    def test_boolean_flags_are_derived_from_the_scripts_argparse(self, tmp_path):
        from office_manager import _script_boolean_flags
        s = tmp_path / "s.py"
        s.write_text(textwrap.dedent("""
            import argparse
            ap = argparse.ArgumentParser()
            ap.add_argument("--months", type=int)
            ap.add_argument("--dry-run", action="store_true")
            ap.add_argument("--no-email", "--quiet", action="store_true")
            ap.add_argument("--keep", action="store_false")
        """))
        assert _script_boolean_flags(s) == {"--dry-run", "--no-email", "--quiet", "--keep"}
        assert _script_boolean_flags(tmp_path / "missing.py") == frozenset()

    def test_real_agent_scripts_yield_their_boolean_flags(self):
        from agents import AGENT_CLASSES  # noqa: F401
        from core.config_loader import get_config
        from office_manager import _script_boolean_flags
        found = 0
        for key, cfg in get_config("office-config")["agents"].items():
            script = ROOT / cfg.get("project_path", "") / cfg.get("script", "")
            if script.is_file() and re.search(r"add_argument\([^)]*--dry-run", script.read_text()):
                assert "--dry-run" in _script_boolean_flags(script), key
                found += 1
        assert found >= 3


# ── 8. who launched it, with what ────────────────────────────────────────────

class TestRunProvenance:
    def test_trigger_comes_from_the_environment(self):
        from core.proc import current_trigger
        assert current_trigger(environ={"SIPP_TRIGGER": "cloud_scheduler"}) == "cloud_scheduler"
        assert current_trigger(environ={}) == "cli"

    def test_start_run_defaults_triggered_by_to_sipp_trigger(self, monkeypatch):
        from core.run_history import RunHistory
        captured = {}
        conn = mock.MagicMock()
        conn.execute.side_effect = lambda sql, p: captured.setdefault("p", p) and \
            mock.MagicMock(fetchone=lambda: {"id": 5})
        h = RunHistory()
        h._connect = lambda: conn
        monkeypatch.setenv("SIPP_TRIGGER", "scheduler")
        h.start_run("ar_checker", "AR", args=["--months", "3"])
        assert captured["p"][2] == "scheduler"
        assert captured["p"][4] == '["--months", "3"]'   # values, not just flag names

    def test_resolved_args_is_what_the_script_receives(self, tmp_path):
        from agents.base_agent import BaseAgent

        class A(BaseAgent):
            key, name = "x", "X"

            def build_args(self, params):
                return self.forward_known_flags(params)

        a = A({"project_path": str(tmp_path), "script": "s.py"})
        assert a.resolved_args({"--months": "3", "--dry-run": True}) == \
            ["--months", "3", "--dry-run"]

    def test_scheduler_and_infra_and_dashboard_set_a_trigger(self):
        assert '"SIPP_TRIGGER": "scheduler"' in (ROOT / "scheduler.py").read_text()
        assert 'value="cloud_scheduler"' in (ROOT / "infra/gcp/__main__.py").read_text()
        assert '"SIPP_TRIGGER", "value": "dashboard"' in (ROOT / "dashboard/state.py").read_text()
