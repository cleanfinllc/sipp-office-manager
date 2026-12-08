"""Defects found by the review of the agent-hardening sprint, each pinned here.

1. ``create_draft_once`` commits, and step 1 called it INSIDE a ``per_item``
   SAVEPOINT — the commit destroyed the savepoint, ``RELEASE`` raised, and the
   day's CF pass stopped at the first ticket that returned to normal.
2. Fixing the dead ``llm_helper`` import switched on LLM tiers that guess an
   identity (which site, which ticket) with no measurement behind them.
3. Exit 2 ("degraded") was graded failure/high, and the O&M runner turned it
   into exit 1.
4. A flag the script does not define was dropped and the run went ahead live.
5. ``kill_tree`` could not signal a group whose leader had been reaped.
6. Vendor mail dates were compared in the sender's wall clock.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
OM = ROOT / "modules" / "om-manager" / "scripts"


# ── 1. per_item and an inner commit ──────────────────────────────────────────

class _PgLikeConn:
    """Models the one Postgres behaviour that matters here: COMMIT ends the
    transaction and every savepoint in it; RELEASE of a missing savepoint is an
    error that aborts the (new) transaction until ROLLBACK."""

    def __init__(self):
        self.savepoints, self.pending, self.durable = [], [], []
        self.aborted = False

    def execute(self, sql, params=()):
        if self.aborted:
            raise RuntimeError("current transaction is aborted")
        word = sql.split()[0].upper()
        if word == "SAVEPOINT":
            self.savepoints.append((sql.split()[1], len(self.pending)))
        elif word == "RELEASE":
            name = sql.split()[-1]
            if name not in [n for n, _ in self.savepoints]:
                self.aborted = True
                raise RuntimeError(f'savepoint "{name}" does not exist')
            self.savepoints = [s for s in self.savepoints if s[0] != name]
        elif word == "ROLLBACK":
            name = sql.split()[-1]
            hit = [s for s in self.savepoints if s[0] == name]
            if not hit:
                self.aborted = True
                raise RuntimeError(f'savepoint "{name}" does not exist')
            del self.pending[hit[0][1]:]
        else:
            self.pending.append(sql)
        return self

    def commit(self):
        self.durable += self.pending
        self.pending, self.savepoints, self.aborted = [], [], False

    def rollback(self):
        self.pending, self.savepoints, self.aborted = [], [], False


class _Health:
    def __init__(self):
        self.failures = []

    def fail(self, reason=""):
        self.failures.append(reason)


class TestPerItemSurvivesAnInnerCommit:
    def test_commit_inside_the_block_does_not_raise_or_poison_the_next_item(self):
        from core.db_items import per_item
        conn, health = _PgLikeConn(), _Health()
        with per_item(conn, "a", health=health):
            conn.execute("UPDATE one")
            conn.commit()                       # what create_draft_once does
        assert conn.durable == ["UPDATE one"]
        assert health.failures, "a destroyed savepoint must be reported"
        with per_item(conn, "b", health=health):   # the loop goes on
            conn.execute("UPDATE two")
        conn.commit()
        assert conn.durable == ["UPDATE one", "UPDATE two"]

    def test_failure_after_an_inner_commit_is_swallowed_and_cleared(self):
        from core.db_items import per_item
        conn, health = _PgLikeConn(), _Health()
        with per_item(conn, "a", health=health):
            conn.execute("UPDATE one")
            conn.commit()
            raise ValueError("boom")
        assert not conn.aborted
        assert any("boom" in f for f in health.failures)

    def test_an_unrelated_release_error_still_raises(self):
        from core.db_items import per_item

        class Broken(_PgLikeConn):
            def execute(self, sql, params=()):
                if sql.startswith("RELEASE"):
                    raise RuntimeError("server closed the connection")
                return super().execute(sql, params)

        with pytest.raises(RuntimeError, match="server closed"):
            with per_item(Broken(), "a"):
                pass


@pytest.fixture(scope="module")
def parse():
    return load_script(OM / "1-parse-alsoEnergy.py", "om_parse_under_review")


class TestCloseoutDraftIsDeferredPastTheSavepoint:
    def test_draft_runs_after_the_item_is_released_and_committed(self, parse, monkeypatch):
        conn, order = _PgLikeConn(), []

        def lifecycle(c, reading, report_date, gmail_service=None):
            c.execute("UPDATE incident_tracker")
            parse._draft_closeout(c, "svc", {"incident_id": 7}, "Site", "Inv 1",
                                  12.0, 11.0, "2026-11-09", "note")
            order.append(("lifecycle_done", len(c.savepoints)))
            return {"new": 0, "updated": 0, "closeout": 1, "normal": 1}

        def draft_now(c, *a):
            order.append(("draft", len(c.savepoints), list(c.durable)))
            c.commit()                           # create_draft_once commits

        monkeypatch.setattr(parse, "apply_cf_incident_lifecycle", lifecycle)
        monkeypatch.setattr(parse, "_draft_closeout_now", draft_now)
        health = _Health()
        monkeypatch.setattr(parse, "HEALTH", health)

        lc = parse.run_cf_lifecycle_item(conn, "cf_x", {}, "2026-11-09", "svc")
        assert lc["closeout"] == 1
        assert order[0] == ("lifecycle_done", 1), "the draft must not run inside the savepoint"
        assert order[1] == ("draft", 0, ["UPDATE incident_tracker"]), \
            "the status move is committed before the draft is created"
        assert health.failures == []
        assert parse._DEFER_CLOSEOUTS is False and parse._DEFERRED_CLOSEOUTS == []

    def test_a_failed_item_drafts_nothing(self, parse, monkeypatch):
        conn, drafted = _PgLikeConn(), []

        def lifecycle(c, reading, report_date, gmail_service=None):
            parse._draft_closeout(c, "svc", {"incident_id": 7}, "S", "I", 1.0, 1.0, "d", "n")
            raise RuntimeError("row failed")

        monkeypatch.setattr(parse, "apply_cf_incident_lifecycle", lifecycle)
        monkeypatch.setattr(parse, "_draft_closeout_now", lambda *a: drafted.append(a))
        monkeypatch.setattr(parse, "HEALTH", _Health())
        assert parse.run_cf_lifecycle_item(conn, "cf_x", {}, "d") is None
        assert drafted == []

    def test_no_feed_calls_the_lifecycle_inside_its_own_per_item(self):
        src = (OM / "1-parse-alsoEnergy.py").read_text()
        assert src.count("with per_item(") == 1, \
            "both feeds go through run_cf_lifecycle_item, which defers the draft"


# ── 2. identity-guessing LLM tiers are opt-in ───────────────────────────────

class TestLlmIdentityTiersAreOptIn:
    @pytest.mark.parametrize("script", ["1-parse-alsoEnergy.py", "3-dispatch.py"])
    def test_gate_is_off_by_default_and_identity_calls_sit_behind_it(self, script):
        src = (OM / script).read_text()
        assert 'os.environ.get("SIPP_OM_LLM_IDENTITY_TIERS", "") == "1"' in src
        lines = src.splitlines()
        for i, line in enumerate(lines):
            if "_oh.resolve_site_name(" in line or "_oh.resolve_inverter_match(" in line:
                guard = "\n".join(lines[max(0, i - 12):i])
                assert "_LLM_IDENTITY" in guard, f"{script}:{i + 1} guesses an identity ungated"

    def test_the_flag_is_off_in_this_process(self, parse, monkeypatch):
        if os.environ.get("SIPP_OM_LLM_IDENTITY_TIERS") == "1":
            pytest.skip("identity tiers deliberately enabled in this environment")
        assert parse._LLM_IDENTITY is False


# ── 3. exit 2 is a warning ──────────────────────────────────────────────────

class _History:
    def __init__(self):
        self.reviews = []

    def save_review(self, run_id, review):
        self.reviews.append((run_id, review))

    def __getattr__(self, name):
        return lambda *a, **k: None


class _LLM:
    def __init__(self, reply):
        self.reply, self._last_review_audit = reply, None

    def is_available(self):
        return True

    def review_output(self, text):
        return self.reply


def _review(agent_key, rc, reply, stdout="", stderr=""):
    from core.supervisor import Supervisor
    return Supervisor(_LLM(reply), _History()).review(
        1, agent_key, agent_key, stdout, stderr, rc, 3.0)


class TestDegradedIsAWarning:
    def test_default_contract_calls_two_yellow_and_other_codes_red(self):
        from core.exit_contract import contract_for
        ec = contract_for("om_manager")
        assert (ec.colour(0), ec.colour(2)) == ("green", "yellow")
        assert ec.colour(1) == ec.colour(3) == ec.colour(-15) == "red"

    def test_infra_check_red_keeps_its_own_meaning(self):
        from core.exit_contract import contract_for
        assert contract_for("infra_check").colour(2) == "red"
        assert contract_for("meter_trueup").colour(2) == "red"

    @pytest.mark.parametrize("reply", [{"approved": False, "notes": "incomplete"},
                                       {"approved": True, "notes": "fine"}])
    def test_a_degraded_run_is_warning_whatever_the_reviewer_thinks(self, reply):
        review = _review("ap_checker", 2, reply, "Exit code 2 = DEGRADED\n")
        assert review["status"] == "warning"
        assert review["risk_level"] == "medium"
        assert review["approved"] is False        # a human still looks at it

    def test_a_warning_does_not_block_downstream_agents(self):
        from core.supervisor import Supervisor
        review = _review("ap_checker", 2, {"approved": False, "notes": "x"})
        ok, _ = Supervisor(None, _History()).can_proceed(review, "cash_management")
        assert ok

    def test_an_argparse_usage_error_is_red_not_degraded(self):
        stderr = ("usage: run-ap-checker.py [-h] [--dry-run]\n"
                  "run-ap-checker.py: error: unrecognized arguments: --bogus\n")
        review = _review("ap_checker", 2, {"approved": True, "notes": "ok"}, "", stderr)
        assert review["status"] == "failure" and review["risk_level"] == "high"

    def test_review_output_no_longer_invents_a_verdict(self):
        from unittest.mock import MagicMock
        from core.llm_client import LLMClient
        client = LLMClient.__new__(LLMClient)
        client._last_review_audit = None
        client._backend_for = lambda task: MagicMock(model="m")
        client._call_json = MagicMock(return_value={"notes": "no verdict"})
        assert "approved" not in client.review_output("out")


@pytest.fixture()
def runner():
    return load_script(OM / "run-om-manager.py", "run_om_manager_review")


class TestOmRunnerPropagatesDegraded:
    @pytest.mark.parametrize("codes,expected", [
        ((0, 0, 0), 0), ((0, 2, 0), 2), ((2, 2, 2), 2),
        ((0, 1, 2), 1), ((0, 3, 0), 1), ((0, -15, 0), 1),
    ])
    def test_worst_step_wins(self, runner, codes, expected):
        results = {f"s{i}": runner.StepResult(c) for i, c in enumerate(codes)}
        assert runner._exit_code(results) == expected

    def test_step_result_is_truthy_only_on_zero(self, runner):
        assert runner.StepResult(0) and not runner.StepResult(2) and not runner.StepResult(1)

    def test_legacy_booleans_still_map(self, runner):
        assert runner._exit_code({"a": True, "b": True}) == 0
        assert runner._exit_code({"a": True, "b": False}) == 1


# ── 4. an unknown flag refuses the run ──────────────────────────────────────

class TestUnknownFlagRefusesTheRun:
    def _agent(self, tmp_path):
        from agents.base_agent import BaseAgent
        script = tmp_path / "s.py"
        script.write_text(
            "import argparse\np = argparse.ArgumentParser()\n"
            "p.add_argument('--dry-run', action='store_true')\n"
            "p.add_argument('--months', type=int)\np.parse_args()\n")

        class _A(BaseAgent):
            def build_args(self, params):
                return self.forward_known_flags(params)

        agent = _A.__new__(_A)
        agent.key, agent.name, agent.config = "t", "T", {}
        agent.script_path = script
        return agent, script

    def test_truthy_unknown_flag_raises(self, tmp_path):
        from agents.base_agent import InvalidParams
        agent, script = self._agent(tmp_path)
        with pytest.raises(InvalidParams, match="no-email"):
            agent.forward_known_flags({"--no-email": True}, script)
        with pytest.raises(InvalidParams):
            agent.forward_known_flags({"month": "2026-09"}, script)

    def test_unset_unknown_flag_is_ignored_and_known_ones_pass(self, tmp_path):
        agent, script = self._agent(tmp_path)
        out = agent.forward_known_flags(
            {"--no-email": False, "note": None, "--months": "3"}, script)
        assert out == ["--months", "3"]


# ── 5. kill_tree reaches the group after the leader is reaped ───────────────

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_kill_tree_kills_a_substep_whose_leader_already_exited(tmp_path):
    from core.proc import kill_tree
    pidfile = tmp_path / "child.pid"
    leader = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess,sys;"
         "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
         f"open(r'{pidfile}','w').write(str(c.pid))"],
        start_new_session=True)
    leader.wait(timeout=20)                      # leader exited AND reaped
    child = int(pidfile.read_text())
    os.kill(child, 0)                            # still running
    kill_tree(leader, grace=1)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        # a zombie reparented to init still answers kill(0) until reaped
        try:
            if open(f"/proc/{child}/stat").read().split()[2] == "Z":
                break
        except OSError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("the sub-step survived kill_tree")


# ── 6. vendor mail dates compare in UTC ─────────────────────────────────────

def test_message_date_is_converted_to_utc_before_the_offset_is_dropped():
    vc = load_script(OM / "7-vendor-correspondence.py", "vendor_corr_review")
    from datetime import datetime
    got = vc._parse_msg_date("Mon, 09 Nov 2026 16:30:00 -0800")
    assert got == datetime(2026, 11, 10, 0, 30)
    assert vc._parse_msg_date("2026-11-09T20:00:00+00:00") == datetime(2026, 11, 9, 20, 0)
    assert vc._parse_msg_date("2026-11-09 20:00:00") == datetime(2026, 11, 9, 20, 0)
