"""Foundation helpers (AGENT_HARDENING_PLAN WS1): run health, per-item
savepoints, script loader, provider errors, period, money, mail text, site
resolver — plus the regressions that motivated them."""
from __future__ import annotations

import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OM = ROOT / "modules" / "om-manager" / "scripts"


# ── RunHealth ───────────────────────────────────────────────────────────────

class TestRunHealth:
    def test_clean_run_is_exit_0(self):
        from core.run_health import RunHealth
        h = RunHealth("x"); h.attempt(5)
        assert h.exit_code() == 0 and not h.is_degraded

    def test_any_failure_degraded_reason_or_side_effect_is_exit_2(self):
        from core.run_health import RunHealth
        h = RunHealth(); h.attempt(3); h.fail("site A 401")
        assert h.exit_code() == 2
        h = RunHealth(); h.degraded("alerts fetch raised")
        assert h.exit_code() == 2
        h = RunHealth(); h.side_effect_failed("reminder email not sent")
        assert h.exit_code() == 2

    def test_all_failed_vs_some_failed(self):
        from core.run_health import RunHealth
        h = RunHealth(); h.attempt(2); h.fail("a")
        assert not h.all_failed
        h.fail("b")
        assert h.all_failed

    def test_fail_without_attempt_still_counts_as_attempted(self):
        from core.run_health import RunHealth
        h = RunHealth(); h.fail("x")
        assert h.attempted == 1 and h.all_failed

    def test_summary_prints_the_convention_because_stdout_is_all_the_reviewer_sees(self, capsys):
        from core.run_health import CONVENTION_NOTE, RunHealth
        h = RunHealth("meter"); h.attempt(2); h.fail("fetch 401")
        h.print_summary()
        out = capsys.readouterr().out
        assert "DEGRADED: " not in out or "fetch 401" in out
        assert "RESULT: DEGRADED (exit 2)" in out and CONVENTION_NOTE in out
        h2 = RunHealth(); h2.print_summary()
        assert "RESULT: OK (exit 0)" in capsys.readouterr().out


# ── per_item ────────────────────────────────────────────────────────────────

class _Conn:
    def __init__(self, fail_rollback=False):
        self.sql: list[str] = []
        self.fail_rollback = fail_rollback

    def execute(self, sql, params=()):
        self.sql.append(sql)
        if self.fail_rollback and sql.startswith("ROLLBACK"):
            raise RuntimeError("connection lost")


class TestPerItem:
    def test_success_releases_the_savepoint(self):
        from core.db_items import per_item
        c = _Conn()
        with per_item(c, "row 1") as r:
            c.execute("INSERT ...")
        assert r.ok
        assert c.sql[0].startswith("SAVEPOINT sp_row_1_") and c.sql[-1].startswith("RELEASE SAVEPOINT")

    def test_failure_rolls_back_to_the_savepoint_swallows_and_records(self):
        from core.db_items import per_item
        from core.run_health import RunHealth
        c, h = _Conn(), RunHealth()
        with per_item(c, "row 2", health=h) as r:
            raise ValueError("boom")
        assert not r.ok and isinstance(r.error, ValueError)
        assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in c.sql)
        assert any(s.startswith("RELEASE SAVEPOINT") for s in c.sql)
        assert h.failed == 1 and "boom" in h.reasons[0]

    def test_loop_continues_past_a_failing_item(self):
        from core.db_items import per_item
        c, done = _Conn(), []
        for i in (1, 2, 3):
            with per_item(c, f"i{i}"):
                if i == 2:
                    raise RuntimeError("bad")
                done.append(i)
        assert done == [1, 3]

    def test_swallow_false_reraises_after_cleanup(self):
        from core.db_items import per_item
        c = _Conn()
        with pytest.raises(KeyError):
            with per_item(c, "x", swallow=False):
                raise KeyError("k")
        assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in c.sql)

    def test_unusable_connection_reraises_the_original_error(self):
        from core.db_items import per_item
        c = _Conn(fail_rollback=True)
        with pytest.raises(ValueError, match="original"):
            with per_item(c, "x"):
                raise ValueError("original")

    def test_savepoint_names_are_sanitised_and_unique(self):
        from core.db_items import _savepoint_name
        a, b = _savepoint_name("inv; DROP TABLE x"), _savepoint_name("inv; DROP TABLE x")
        assert a != b and all(ch.isalnum() or ch == "_" for ch in a)


# ── script loader and the dead llm_helper import ────────────────────────────

class TestScriptLoader:
    def test_loads_a_hyphenated_file_and_caches(self, tmp_path):
        from core.script_loader import load_script
        f = tmp_path / "my-helper.py"
        f.write_text("VALUE = 7\n")
        m1 = load_script(f, "my_helper_under_test")
        assert m1.VALUE == 7 and load_script(f, "my_helper_under_test") is m1

    def test_try_load_returns_none_and_does_not_leave_a_broken_module(self, tmp_path):
        from core.script_loader import try_load_script
        f = tmp_path / "broken-helper.py"
        f.write_text("raise RuntimeError('nope')\n")
        assert try_load_script(f, "broken_helper_under_test") is None
        assert "broken_helper_under_test" not in sys.modules

    @pytest.mark.parametrize("script", ["4-monitor-threads.py", "3-dispatch.py",
                                         "1-parse-alsoEnergy.py", "setup-om-db.py"])
    def test_no_script_still_does_the_import_that_can_never_succeed(self, script):
        src = (OM / script).read_text()
        assert "import llm_helper" not in src, \
            "the file is llm-helper.py; `import llm_helper` always failed and left every LLM tier dead"
        assert 'try_load_script(' in src and '"llm-helper.py"' in src

    def test_llm_helper_actually_loads_by_path(self):
        from core.script_loader import load_script
        mod = load_script(OM / "llm-helper.py", "llm_helper")
        assert callable(mod.analyse_vendor_reply) and callable(mod.resolve_site_name)


class TestMonitorThreadsLlmPath:
    @pytest.fixture(scope="class")
    def mt(self):
        from core.script_loader import load_script
        return load_script(OM / "4-monitor-threads.py", "om_monitor_threads_under_test")

    def test_llm_path_is_now_active(self, mt):
        assert mt._LLM_OK is True

    def test_a_quote_with_no_amount_does_not_raise_or_invent_one(self, mt, monkeypatch):
        class Stub:
            @staticmethod
            def analyse_vendor_reply(text):
                return {"has_quote": True, "quote_amount": None, "is_complete": False}
        monkeypatch.setattr(mt, "_oh", Stub); monkeypatch.setattr(mt, "_LLM_OK", True)
        assert mt.detect_quote("we will send pricing next week") == (False, None)

    def test_a_quote_with_no_amount_falls_back_to_the_keyword_figure(self, mt, monkeypatch):
        class Stub:
            @staticmethod
            def analyse_vendor_reply(text):
                return {"has_quote": True, "quote_amount": "N/A"}
        monkeypatch.setattr(mt, "_oh", Stub); monkeypatch.setattr(mt, "_LLM_OK", True)
        assert mt.detect_quote("quote for the repair: $2,400") == (True, 2400.0)

    def test_string_and_numeric_amounts_are_coerced(self, mt, monkeypatch):
        class Stub:
            amount = "$1,500.50"
            @classmethod
            def analyse_vendor_reply(cls, text):
                return {"has_quote": True, "quote_amount": cls.amount}
        monkeypatch.setattr(mt, "_oh", Stub); monkeypatch.setattr(mt, "_LLM_OK", True)
        assert mt.detect_quote("x") == (True, 1500.5)
        Stub.amount = 0
        assert mt.detect_quote("pricing: $0") == (False, None)


# ── provider errors ─────────────────────────────────────────────────────────

class TestProviderErrors:
    def test_hierarchy(self):
        from core.providers.monitoring.errors import (
            ProviderAuthError, ProviderError, ProviderUnavailable)
        assert issubclass(ProviderAuthError, ProviderError)
        assert issubclass(ProviderUnavailable, ProviderError)

    def test_site_fetch_result_separates_empty_from_failed(self):
        from core.providers.monitoring.errors import SiteFetchResult
        r = SiteFetchResult()
        r.record_ok(1, [])                    # asked, genuinely nothing
        r.record_ok(2, ["alert"])
        r.record_failure(3, RuntimeError("429"))
        assert r.ok_sites == {1, 2} and list(r.failed_sites) == [3]
        assert r.items == ["alert"] and not r.complete and not r.all_failed

    def test_all_failed(self):
        from core.providers.monitoring.errors import SiteFetchResult
        r = SiteFetchResult(); r.record_failure("a", "401"); r.record_failure("b", "401")
        assert r.all_failed


# ── period ──────────────────────────────────────────────────────────────────

class TestPeriod:
    def test_previous_period_wraps_the_year(self):
        """The DSCR monitor kept today.year while wrapping the month: on
        2027-01-05 it computed (2027, 12)."""
        from core.finance.period import previous_period
        assert previous_period(date(2027, 1, 5)) == (2026, 12)
        assert previous_period(date(2026, 11, 10)) == (2026, 10)
        assert previous_period(date(2026, 3, 1)) == (2026, 2)

    def test_require_closed_refuses_future_and_current_months(self):
        from core.finance.period import require_closed
        require_closed(2026, 10, date(2026, 11, 10))
        for y, m in ((2026, 11), (2026, 12), (2027, 12)):
            with pytest.raises(ValueError, match="not closed"):
                require_closed(y, m, date(2026, 11, 10))
        with pytest.raises(ValueError):
            require_closed(2027, 12, date(2027, 1, 5))

    def test_trailing_months_oldest_first_across_a_year_boundary(self):
        from core.finance.period import trailing_months
        assert trailing_months(2026, 2, 4) == [(2025, 11), (2025, 12), (2026, 1), (2026, 2)]
        assert len(trailing_months(2026, 10, 12)) == 12

    def test_month_end_leap_and_bad_month(self):
        from core.finance.period import month_end
        assert month_end(2028, 2) == date(2028, 2, 29) and month_end(2027, 2) == date(2027, 2, 28)
        with pytest.raises(ValueError):
            month_end(2026, 13)

    @pytest.mark.parametrize("text,kind,start,end", [
        ("2026-10", "month", date(2026, 10, 1), date(2026, 10, 31)),
        ("2026-Q4", "quarter", date(2026, 10, 1), date(2026, 12, 31)),
        ("2026-q1", "quarter", date(2026, 1, 1), date(2026, 3, 31)),
        ("2026", "year", date(2026, 1, 1), date(2026, 12, 31)),
    ])
    def test_parse_period(self, text, kind, start, end):
        from core.finance.period import parse_period
        p = parse_period(text)
        assert (p.kind, p.start, p.end) == (kind, start, end)

    @pytest.mark.parametrize("bad", ["2026-13", "2026-Q5", "2026-00", "Q4", "", "10/2026", "2026-1"])
    def test_parse_period_rejects(self, bad):
        from core.finance.period import parse_period
        with pytest.raises(ValueError):
            parse_period(bad)


# ── money ───────────────────────────────────────────────────────────────────

class TestMoney:
    @pytest.mark.parametrize("text,expected", [
        ("$1,234.56", "1234.56"), ("(1,234.56)", "-1234.56"), ("-$5.00", "-5.00"),
        ("USD 500", "500"), ("1.234,56", "1234.56"), ("1,5", "1.5"), ("12,345", "12345"),
        ("1.234.567", "1234567"), ("45.00 CR", "-45.00"), (100, "100"), (12.5, "12.5"),
        ("  $ 7 ", "7"),
    ])
    def test_parse_amount(self, text, expected):
        from core.money import parse_amount
        assert parse_amount(text) == Decimal(expected)

    @pytest.mark.parametrize("text", ["", "--", "Loading", "N/A", None, True, float("nan"), "$"])
    def test_unparseable_is_none_never_zero(self, text):
        from core.money import parse_amount
        assert parse_amount(text) is None

    @pytest.mark.parametrize("text,expected", [
        ("2026-03-30", date(2026, 3, 30)), ("3/30/2026", date(2026, 3, 30)),
        ("30-Mar-2026", date(2026, 3, 30)), ("March 30, 2026", date(2026, 3, 30)),
        ("2026-03-31T01:42:33+00:00", date(2026, 3, 31)),
        ("Mon, 30 Mar 2026 18:42:33 -0700", date(2026, 3, 30)),
    ])
    def test_parse_date(self, text, expected):
        from core.money import parse_date
        assert parse_date(text, today=date(2026, 11, 10)) == expected

    @pytest.mark.parametrize("text", ["2026-13-45", "2062-01-01", "1999-12-31", "", "garbage", None])
    def test_impossible_or_out_of_window_dates_are_none(self, text):
        from core.money import parse_date
        assert parse_date(text, today=date(2026, 11, 10)) is None


# ── mail text ───────────────────────────────────────────────────────────────

class TestMailText:
    def test_quoted_dispatch_amounts_do_not_survive(self):
        """Every dispatch says 'All cost items over $500 require written
        approval'; a reply quoting it must not read as a $500 quote."""
        from core.mail_text import strip_quoted_history
        reply = ("Received, ETA Thursday.\n\nOn Mon, Aug 3, 2026, Ops wrote:\n"
                 "> provide a written quote before ordering\n> cost items over $500 require approval")
        out = strip_quoted_history(reply)
        assert out == "Received, ETA Thursday." and "$500" not in out

    def test_stops_at_a_from_header_and_outlook_rule(self):
        from core.mail_text import strip_quoted_history
        assert strip_quoted_history("ok\nFrom: a@b.com\nSent: x\nold $900") == "ok"
        assert strip_quoted_history("ok\n________________\nold") == "ok"

    def _vendors(self):
        from core.mail_text import vendor_identity
        return [vendor_identity(3, "Acme Pest", "jdoe@acmepest.example", "Vegetation/Pest Control"),
                vendor_identity(7, "Ridgeline", "pinehollow.owner@yahoo.com", "O&M/Service")]

    def test_relay_subdomain_and_consumer_rules(self):
        from core.mail_text import vendor_for_sender
        v = self._vendors()
        assert vendor_for_sender("\"'Acme Pest' via Operations\" <operations@tenant.example>", v)["vendor_id"] == 3
        assert vendor_for_sender("T <conversations@svc-mailer.acmepest.example>", v)["vendor_id"] == 3
        assert vendor_for_sender("Someone <random@yahoo.com>", v) is None
        assert vendor_for_sender("Jeff <pinehollow.owner@yahoo.com>", v)["vendor_id"] == 7
        assert vendor_for_sender("", v) is None


# ── site resolver ───────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _SiteConn:
    def __init__(self, registry, seen=()):
        self.registry, self.seen = registry, seen

    def execute(self, sql, params=()):
        if "FROM site_registry" in sql:
            return _Cur(self.registry)
        return _Cur(list(self.seen))


def _reg(site_id, project_co, short):
    return {"site_id": site_id, "project_co": project_co, "short_name": short}


class TestSiteResolver:
    REG = [_reg(1, "Fairhaven Solar LLC", "Fairhaven"),
           _reg(5, "Pine Hollow Grange Solar LLC", "Pine Hollow"),
           _reg(3, "Maplewood Ave Solar LLC", "NVSD"),
           _reg(4, "Cedar Falls Annex Solar LLC", "Cedar Falls")]

    def test_unique_hint_resolves(self):
        from core.site_resolver import resolve_site
        c = _SiteConn(self.REG)
        assert resolve_site(c, "Wasp Infestation - Pine Hollow") == (5, "Pine Hollow Grange Solar LLC")
        assert resolve_site(c, "fairhaven")[0] == 1

    def test_ambiguous_hint_is_none_never_first_hit(self):
        """'Cedar Falls' used to match whichever NVSD-area row came first. A hint
        naming two different sites resolves to neither."""
        from core.site_resolver import resolve_site
        c = _SiteConn(self.REG + [_reg(9, "Cedar Falls Schools Solar LLC", "Cedar Falls Schools")])
        assert resolve_site(c, "Cedar Falls Schools and Cedar Falls") == (None, None)
        assert resolve_site(c, "Cedar Falls visit")[0] == 4     # only one site named

    def test_exact_name_beats_substring_ambiguity(self):
        from core.site_resolver import resolve_site
        c = _SiteConn(self.REG + [_reg(9, "Cedar Falls Schools Solar LLC", "Cedar Falls Schools")])
        assert resolve_site(c, "Cedar Falls")[0] == 4

    def test_two_sites_sharing_a_substring_is_none(self):
        from core.site_resolver import resolve_site
        c = _SiteConn([_reg(1, "A Solar LLC", "Plant North"), _reg(2, "B Solar LLC", "Plant South")])
        assert resolve_site(c, "visit to Plant") == (None, None)

    def test_tiny_or_empty_hints_never_match(self):
        from core.site_resolver import resolve_site
        c = _SiteConn(self.REG)
        assert resolve_site(c, "") == (None, None)
        assert resolve_site(c, "a") == (None, None)

    def test_falls_back_to_seen_incident_names_under_the_same_rule(self):
        from core.site_resolver import resolve_site
        c = _SiteConn([], seen=[{"ae_site_name": "City of Riverton - Depot 3", "site_id": 2}])
        assert resolve_site(c, "depot 3 at city of riverton - depot 3") == (2, "City of Riverton - Depot 3")
        c2 = _SiteConn([], seen=[{"ae_site_name": "Plant North", "site_id": 1},
                                 {"ae_site_name": "Plant South", "site_id": 2}])
        assert resolve_site(c2, "Plant") == (None, None)

    def test_resolver_never_writes(self):
        import inspect
        import core.site_resolver as sr
        src = inspect.getsource(sr)
        assert "UPDATE" not in src and "INSERT" not in src
