"""
Log Checker — post-run log analysis to catch real bugs vs false positives.

Scans agent stdout/stderr for real error patterns, suppresses known-good
noise per agent, and optionally uses Gemini for a final verdict.

Integrated into Supervisor.review() so exit-code-0 runs that contain
real bugs get flagged instead of silently passing as "success".
"""
from __future__ import annotations

import re
import structlog
from dataclasses import dataclass, field

logger = structlog.get_logger(__name__)

# ── Result types ───────────────────────────────────────────────────────────────

@dataclass
class Bug:
    severity: str      # 'critical' | 'error' | 'warning'
    description: str   # human-readable label for the pattern matched
    line: str          # the offending log line (stripped)
    line_number: int = 0

@dataclass
class LogCheckResult:
    bugs: list[Bug] = field(default_factory=list)
    suppressed_patterns: list[str] = field(default_factory=list)
    has_real_bugs: bool = False
    override_status: str | None = None   # set when rc==0 but real bugs found
    llm_verdict: str | None = None
    checked_lines: int = 0

    @property
    def critical_count(self) -> int:
        return sum(1 for b in self.bugs if b.severity == "critical")

    @property
    def error_count(self) -> int:
        return sum(1 for b in self.bugs if b.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for b in self.bugs if b.severity == "warning")

    def as_findings(self) -> list[str]:
        """Flatten into strings suitable for supervisor key_findings."""
        out = []
        if self.critical_count:
            out.append(f"[LOG] {self.critical_count} critical error(s) detected in output")
        if self.error_count:
            out.append(f"[LOG] {self.error_count} error(s) detected in output")
        for bug in self.bugs[:6]:
            out.append(f"  [{bug.severity.upper()} L{bug.line_number}] {bug.description}: {bug.line[:120]}")
        if self.llm_verdict:
            out.append(f"[LOG/LLM] {self.llm_verdict}")
        return out

    def summary_line(self) -> str:
        parts = []
        if self.critical_count:
            parts.append(f"{self.critical_count} critical")
        if self.error_count:
            parts.append(f"{self.error_count} error(s)")
        if self.warning_count:
            parts.append(f"{self.warning_count} warning(s)")
        if not parts:
            return "no issues detected"
        suppressed = f" ({len(self.suppressed_patterns)} known-good patterns suppressed)" if self.suppressed_patterns else ""
        return ", ".join(parts) + suppressed

# ── Universal error patterns ───────────────────────────────────────────────────
# Applied to every agent run regardless of agent_key.

_CRITICAL_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^Traceback \(most recent call last\)", re.M),
     "Python traceback"),
    (re.compile(
        r"\b(AttributeError|KeyError|ValueError|TypeError|NameError|"
        r"ImportError|ModuleNotFoundError|RuntimeError|OSError|"
        r"FileNotFoundError|PermissionError|IndexError|StopIteration)\s*:",
        re.I),
     "Python exception"),
    (re.compile(r"psycopg2\.(OperationalError|ProgrammingError|InterfaceError|DatabaseError)", re.I),
     "Database error"),
    (re.compile(r"google\.auth\.exceptions\.\w+", re.I),
     "GCP auth error"),
    (re.compile(r"(invalid_grant|Token has been expired or revoked|credentials.*invalid)", re.I),
     "Auth token error"),
    (re.compile(r"^(FATAL|CRITICAL)\b", re.M | re.I),
     "Fatal/critical log entry"),
    (re.compile(r'relation ".*?" does not exist', re.I),
     "Missing DB table"),
    (re.compile(r"(connection refused|connection reset by peer|no route to host)", re.I),
     "Network connection error"),
    (re.compile(r"(ssl\.SSLError|certificate verify failed|CERTIFICATE_VERIFY_FAILED)", re.I),
     "SSL/TLS error"),
    (re.compile(r"(ServiceUnavailable|InternalServerError|DeadlineExceeded)", re.I),
     "GCP service error"),
    (re.compile(r"(Secret .* not found|permission.*denied.*secret|could not access secret|secret.*not accessible)", re.I),
     "GCP Secret Manager error"),
]

_ERROR_PATTERNS: list[tuple[re.Pattern, str]] = [
    # Only the literal count "0 ERROR ..." is exempt. The old exemption was any
    # later "<n> rows/items/files", which hid "ERROR: failed to insert 45 rows".
    (re.compile(r"(?<!\b0 )\bERROR\b", re.M),
     "Error log entry"),
    (re.compile(r"HTTP (4[0-9]{2}|5[0-9]{2})\b", re.I),
     "HTTP error response"),
    (re.compile(r"(google\.api_core\.exceptions\.|googleapiclient\.errors\.HttpError)"),
     "Google API error"),
    (re.compile(r"(quota.*exceeded|rate.?limit.*exceeded)", re.I),
     "API quota/rate limit"),
    (re.compile(r"(unexpected.*null|null pointer|NoneType.*has no attribute)", re.I),
     "Null reference error"),
    (re.compile(r"(disk.*full|no space left|IOError)", re.I),
     "Disk/IO error"),
    (re.compile(r"(JSONDecodeError|json\.decoder\.JSONDecodeError|Expecting value.*JSON)", re.I),
     "JSON parse error"),
    (re.compile(r"(failed to upload|upload.*failed|download.*failed|failed to download)", re.I),
     "File transfer error"),
]

_WARNING_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bWARNING\b", re.M),
     "Warning log entry"),
    (re.compile(r"(DeprecationWarning|UserWarning|FutureWarning)", re.I),
     "Python deprecation warning"),
    (re.compile(r"retry\s+\d+/\d+", re.I),
     "Retry attempt"),
    (re.compile(r"(slow query|took \d{4,}ms|latency.*\d{4,}ms)", re.I),
     "Slow operation"),
]

# ── Per-agent known-good suppression list ─────────────────────────────────────
# Patterns that would match the above but are EXPECTED for this agent.
# Add new entries here as you discover agent-specific noise.

_AGENT_SUPPRESSIONS: dict[str, list[re.Pattern]] = {
    "ar_checker": [
        re.compile(r"\b0 unmatched", re.I),
        re.compile(r"no deposits found (this period|for)", re.I),
        re.compile(r"WARNING.*deposit.*not.*matched", re.I),
        re.compile(r"WARNING.*no bank file", re.I),
        re.compile(r"UserWarning.*pandas", re.I),
        re.compile(r"\[cloud\] QBO credentials written back to Secret Manager", re.I),
    ],
    "ap_checker": [
        re.compile(r"no new invoices", re.I),
        re.compile(r"\b0 items? (to process|found|fetched)", re.I),
        re.compile(r"WARNING.*classification.*low.?confidence", re.I),
        re.compile(r"WARNING.*LLM.*skipped", re.I),
        re.compile(r"no gmail messages", re.I),
    ],
    "om_manager": [
        re.compile(r"no (new )?alerts( found)?", re.I),
        re.compile(r"no incidents (this|found)", re.I),
        re.compile(r"WARNING.*no sites found for", re.I),
        re.compile(r"no vendor threads", re.I),
        re.compile(r"\b0 dispatch", re.I),
    ],
    "ppa_invoicing": [
        re.compile(r"\b0 invoices (sent|created|drafted|generated)", re.I),
        re.compile(r"\[?dry.?run\]?", re.I),
        re.compile(r"WARNING.*already invoiced", re.I),
        re.compile(r"DRAFT EXISTS", re.I),
        re.compile(r"SENT EXISTS", re.I),
        re.compile(r"BILLING FLAGS", re.I),
    ],
    "cash_management": [
        re.compile(r"WARNING.*projected deficit", re.I),
        re.compile(r"deficit.*\$[\d,]+", re.I),
        re.compile(r"WARNING.*reserve", re.I),
    ],
    "file_renamer": [
        re.compile(r"no files to process", re.I),
        re.compile(r"\b0 files (renamed|found|processed|scanned)", re.I),
        re.compile(r"WARNING.*already renamed", re.I),
    ],
    "bank_downloader": [
        re.compile(r"no new (bank )?statements", re.I),
        re.compile(r"already downloaded", re.I),
        re.compile(r"WARNING.*skipping.*already exists", re.I),
    ],
}

# ── LogChecker ─────────────────────────────────────────────────────────────────

class LogChecker:
    """
    Scans agent stdout+stderr for real bugs vs known-good noise.

    Instantiate once (in Supervisor.__init__) and reuse across runs.
    Pass the llm_client for Gemini deep analysis on flagged runs.
    """

    def __init__(self, llm_client=None):
        self._llm = llm_client

    def check(self, stdout: str, stderr: str, agent_key: str,
              returncode: int) -> LogCheckResult:
        """
        Full check: regex scan of all lines + optional Gemini confirmation.

        Returns LogCheckResult with:
          - bugs found, severity-classified
          - suppressed_patterns (known-good noise that was filtered)
          - override_status: 'warning'|'failure' when rc==0 but real bugs exist
          - llm_verdict: Gemini's one-sentence assessment (if available and bugs found)
        """
        combined = (stdout + "\n" + stderr).strip()
        lines = combined.splitlines() if combined else []
        result = LogCheckResult(checked_lines=len(lines))

        suppression_patterns = _AGENT_SUPPRESSIONS.get(agent_key, [])

        for i, raw_line in enumerate(lines, 1):
            line = raw_line.strip()
            if not line:
                continue

            # Check suppression first
            suppressed_reason = self._match_suppression(line, suppression_patterns)
            if suppressed_reason:
                if suppressed_reason not in result.suppressed_patterns:
                    result.suppressed_patterns.append(suppressed_reason)
                continue

            # Check critical → error → warning (first match wins per line)
            bug = self._classify_line(line, i)
            if bug:
                result.bugs.append(bug)

        # Deduplicate: keep first occurrence per (severity, description) pair
        result.bugs = self._deduplicate(result.bugs)

        result.has_real_bugs = result.critical_count > 0 or result.error_count > 0

        if result.has_real_bugs and returncode == 0:
            result.override_status = "failure" if result.critical_count > 0 else "warning"

        # Gemini deep analysis only when regex found something (avoid burning quota on clean runs)
        if result.has_real_bugs and self._llm and self._llm.is_available():
            result.llm_verdict = self._gemini_analyze(stdout, stderr, agent_key, returncode)

        if result.bugs or result.suppressed_patterns:
            logger.info(
                f"[log_checker] {agent_key}: {result.summary_line()} "
                f"in {result.checked_lines} lines"
            )

        return result

    # ── Internal ──────────────────────────────────────────────────────────────

    @staticmethod
    def _match_suppression(line: str, patterns: list[re.Pattern]) -> str | None:
        for pat in patterns:
            if pat.search(line):
                return pat.pattern
        return None

    @staticmethod
    def _classify_line(line: str, line_number: int) -> Bug | None:
        for pat, desc in _CRITICAL_PATTERNS:
            if pat.search(line):
                return Bug("critical", desc, line, line_number)
        for pat, desc in _ERROR_PATTERNS:
            if pat.search(line):
                return Bug("error", desc, line, line_number)
        for pat, desc in _WARNING_PATTERNS:
            if pat.search(line):
                return Bug("warning", desc, line, line_number)
        return None

    @staticmethod
    def _deduplicate(bugs: list[Bug]) -> list[Bug]:
        seen: set[tuple] = set()
        out = []
        for bug in bugs:
            key = (bug.severity, bug.description)
            if key not in seen:
                seen.add(key)
                out.append(bug)
        return out

    def _gemini_analyze(self, stdout: str, stderr: str, agent_key: str,
                        returncode: int) -> str | None:
        try:
            from core.gemini_helper import call_gemini_text
            from core.prompts import render
            sample = (stdout + "\n--- STDERR ---\n" + stderr)[:6000]
            return call_gemini_text(
                system=render("log_checker_analyze"),
                user=render("log_checker_analyze_user", agent_key=str(agent_key),
                            returncode=str(returncode), output=sample),
            )
        except Exception as e:
            logger.debug(f"LogChecker Gemini analysis failed: {e}")
            return None
