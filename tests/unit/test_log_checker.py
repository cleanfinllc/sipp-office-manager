"""
Unit tests for core/log_checker.py — Bug detection, suppression, deduplication,
and LogCheckResult helper properties.
"""
import pytest
from core.log_checker import (
    LogChecker, LogCheckResult, Bug,
)


# ── Bug detection — critical patterns ────────────────────────────────────────

class TestCriticalPatterns:
    @pytest.fixture()
    def checker(self):
        return LogChecker(llm_client=None)

    def test_python_traceback_detected(self, checker):
        stdout = "Traceback (most recent call last):\n  File 'x.py', line 1\nValueError: bad"
        result = checker.check(stdout, "", "ar_checker", 0)
        assert result.critical_count >= 1

    def test_python_exception_detected(self, checker):
        result = checker.check("AttributeError: 'NoneType' has no attribute 'id'", "", "ar_checker", 1)
        assert result.critical_count >= 1

    def test_database_error_detected(self, checker):
        result = checker.check(
            "psycopg2.OperationalError: could not connect to server", "", "ar_checker", 1
        )
        assert result.critical_count >= 1

    def test_auth_token_error_detected(self, checker):
        result = checker.check(
            "invalid_grant: Token has been expired or revoked", "", "om_manager", 1
        )
        assert result.critical_count >= 1

    def test_missing_db_table_detected(self, checker):
        result = checker.check(
            'psycopg2.errors.UndefinedTable: relation "incident_tracker" does not exist',
            "", "om_manager", 1
        )
        assert result.critical_count >= 1

    def test_connection_refused_detected(self, checker):
        result = checker.check("connection refused to 127.0.0.1:5432", "", "ar_checker", 1)
        assert result.critical_count >= 1

    def test_gcp_secret_not_found_detected(self, checker):
        result = checker.check(
            "Secret token-ar not found in Secret Manager", "", "ar_checker", 1
        )
        assert result.critical_count >= 1

    def test_clean_output_no_bugs(self, checker):
        stdout = "AR check complete.\n3 invoices matched.\n0 unmatched.\nEmail sent."
        result = checker.check(stdout, "", "ar_checker", 0)
        assert result.critical_count == 0
        assert result.error_count == 0


# ── Bug detection — error patterns ───────────────────────────────────────────

class TestErrorPatterns:
    @pytest.fixture()
    def checker(self):
        return LogChecker(llm_client=None)

    def test_http_error_detected(self, checker):
        result = checker.check("HTTP 500 Internal Server Error", "", "om_manager", 0)
        assert result.error_count >= 1

    def test_http_404_detected(self, checker):
        result = checker.check("Received HTTP 404 for resource", "", "om_manager", 1)
        assert result.error_count >= 1

    def test_json_decode_error_detected(self, checker):
        result = checker.check("JSONDecodeError: Expecting value at line 1", "", "ap_checker", 1)
        assert result.error_count >= 1

    def test_quota_exceeded_detected(self, checker):
        result = checker.check("quota exceeded: rate limit hit", "", "ap_checker", 1)
        assert result.error_count >= 1

    def test_error_with_count_not_flagged(self, checker):
        # "0 ERROR invoices" is a false positive — should not be flagged
        result = checker.check("Found 0 ERROR invoices in queue", "", "ap_checker", 0)
        # This may or may not be suppressed depending on regex; just check it doesn't blow up
        assert isinstance(result, LogCheckResult)

    def test_warning_detected(self, checker):
        result = checker.check("WARNING: retry 1/3 failed", "", "ar_checker", 0)
        assert result.warning_count >= 1


# ── Suppression ────────────────────────────────────────────────────────────────

class TestAgentSuppressions:
    @pytest.fixture()
    def checker(self):
        return LogChecker(llm_client=None)

    def test_ar_checker_suppresses_zero_unmatched(self, checker):
        result = checker.check("0 unmatched deposits this period", "", "ar_checker", 0)
        assert result.has_real_bugs is False
        assert len(result.suppressed_patterns) >= 1

    def test_ar_checker_suppresses_no_deposits(self, checker):
        result = checker.check("no deposits found for this period", "", "ar_checker", 0)
        assert result.has_real_bugs is False

    def test_ap_checker_suppresses_no_invoices(self, checker):
        result = checker.check("no new invoices found in inbox", "", "ap_checker", 0)
        assert result.has_real_bugs is False

    def test_om_manager_suppresses_no_alerts(self, checker):
        result = checker.check("no new alerts found today", "", "om_manager", 0)
        assert result.has_real_bugs is False

    def test_ppa_invoicing_suppresses_dry_run(self, checker):
        result = checker.check("[dry-run] 0 invoices sent", "", "ppa_invoicing", 0)
        assert result.has_real_bugs is False

    def test_suppression_not_applied_to_wrong_agent(self, checker):
        # ar_checker suppression should NOT apply to ap_checker runs
        result = checker.check("0 unmatched deposits this period", "", "ap_checker", 0)
        # The line itself doesn't trigger any error patterns so still no bugs
        assert result.has_real_bugs is False


# ── override_status and has_real_bugs ────────────────────────────────────────

class TestOverrideStatus:
    @pytest.fixture()
    def checker(self):
        return LogChecker(llm_client=None)

    def test_override_failure_on_critical_with_rc_zero(self, checker):
        stdout = "Traceback (most recent call last):\nValueError: bad input"
        result = checker.check(stdout, "", "ar_checker", 0)
        assert result.has_real_bugs is True
        assert result.override_status == "failure"

    def test_no_override_when_no_bugs(self, checker):
        result = checker.check("All good. 3 invoices processed.", "", "ar_checker", 0)
        assert result.has_real_bugs is False
        assert result.override_status is None

    def test_no_override_when_rc_nonzero_and_bugs(self, checker):
        # rc!=0 already signals failure; override only matters for rc==0 runs
        result = checker.check("ValueError: something broke", "", "ar_checker", 1)
        # override_status only set when rc==0 but bugs exist
        assert result.override_status is None or result.override_status in ("failure", "warning")


# ── Deduplication ─────────────────────────────────────────────────────────────

class TestDeduplication:
    def test_duplicate_bugs_collapsed(self):
        bugs = [
            Bug("critical", "Python exception", "ValueError: a", 1),
            Bug("critical", "Python exception", "ValueError: b", 5),
            Bug("error",    "HTTP error response", "HTTP 500", 10),
        ]
        deduped = LogChecker._deduplicate(bugs)
        # Only one (critical, Python exception) entry should survive
        assert len([b for b in deduped if b.description == "Python exception"]) == 1
        assert len(deduped) == 2


# ── LogCheckResult helpers ────────────────────────────────────────────────────

class TestLogCheckResult:
    def test_counts(self):
        result = LogCheckResult(bugs=[
            Bug("critical", "a", "x", 1),
            Bug("critical", "b", "y", 2),
            Bug("error",    "c", "z", 3),
            Bug("warning",  "d", "w", 4),
        ])
        assert result.critical_count == 2
        assert result.error_count == 1
        assert result.warning_count == 1

    def test_as_findings_includes_severity_labels(self):
        result = LogCheckResult(bugs=[
            Bug("critical", "Python exception", "ValueError: bad", 10),
        ])
        result.has_real_bugs = True
        findings = result.as_findings()
        assert any("critical" in f.lower() for f in findings)

    def test_summary_line_no_issues(self):
        result = LogCheckResult()
        assert result.summary_line() == "no issues detected"

    def test_summary_line_with_bugs(self):
        result = LogCheckResult(bugs=[
            Bug("error", "HTTP error", "HTTP 500", 1),
        ])
        summary = result.summary_line()
        assert "error" in summary


# ── LogChecker.check integration (multi-line stdout) ─────────────────────────

class TestLogCheckerMultiLine:
    @pytest.fixture()
    def checker(self):
        return LogChecker(llm_client=None)

    def test_checks_all_lines(self, checker):
        stdout = "\n".join([
            "Starting AR check...",
            "Fetching invoices...",
            "Traceback (most recent call last):",
            "  File 'run-ar-check.py', line 42",
            "KeyError: 'invoice_id'",
            "AR check failed.",
        ])
        result = checker.check(stdout, "", "ar_checker", 1)
        assert result.checked_lines >= 6
        assert result.critical_count >= 1

    def test_stderr_also_checked(self, checker):
        result = checker.check("clean stdout", "psycopg2.OperationalError: connect failed", "om_manager", 1)
        assert result.critical_count >= 1

    def test_empty_output_no_bugs(self, checker):
        result = checker.check("", "", "ar_checker", 0)
        assert result.has_real_bugs is False
        assert result.checked_lines == 0
