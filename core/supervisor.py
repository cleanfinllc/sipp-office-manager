"""
Office Manager — Supervisor
=====================================
Reviews agent outputs using LLM and decides whether results are approved,
need flagging, or require human intervention.

The supervisor:
  - Reviews every agent run after completion
  - Assigns a status: success / warning / failure / partial
  - Extracts key findings and action items
  - Writes the review to run history DB
  - Can block downstream agents if an upstream step failed critically
"""

from __future__ import annotations

import re

import structlog

from core.exit_contract import contract_for, is_usage_error
from core.log_checker import LogChecker
from core.llm_audit import log_llm_audit

logger = structlog.get_logger(__name__)

# Thresholds for auto-approval (no LLM review needed)
AUTO_APPROVE_RETURNCODE = 0          # only approve clean exits
AUTO_APPROVE_MAX_STDERR_LEN = 200    # ignore tiny stderr (warnings ok)

_DEFICIT_WORD = re.compile(r"\b(deficit|shortfall)s?\b")
_NEGATED = re.compile(
    r"\b(no|zero|without|none|not any|0|\$0(?:\.0+)?)\s+(?:cash\s+)?(deficit|shortfall)s?\b"
    r"|\b(deficit|shortfall)s?\s*(?:[:=]|of|is|was)?\s*(?:none|nil|\$?0(?:\.0+)?)(?![\d,.]*\d)"
)


def _reports_deficit(text_lower: str) -> bool:
    """True when a line names a deficit/shortfall that is not negated or zero."""
    for line in text_lower.splitlines():
        if _DEFICIT_WORD.search(line) and not _NEGATED.search(line):
            return True
    return False


class Supervisor:
    """Reviews agent outputs and produces structured assessments."""

    def __init__(self, llm_client, run_history):
        self.llm = llm_client
        self.history = run_history
        self.log_checker = LogChecker(llm_client)

    def review(self, run_id: int, agent_key: str, agent_name: str,
               stdout: str, stderr: str, returncode: int,
               duration_seconds: float) -> dict:
        """
        Review a completed agent run.

        Returns assessment dict:
        {
          "approved": bool,
          "status": str,          # success | warning | failure | partial
          "headline": str,
          "key_findings": list,
          "action_required": bool,
          "action_items": list,
          "risk_level": str,      # low | medium | high
          "full_summary": str,
          "reviewed_by": str      # "llm" | "rule_engine"
        }
        """
        # Step 1: scan full logs for real bugs regardless of exit code
        log_check = self.log_checker.check(stdout, stderr, agent_key, returncode)
        if log_check.bugs:
            logger.info(
                f"[log_checker] {agent_key}: {log_check.summary_line()} "
                f"(override_status={log_check.override_status})"
            )

        # If log check found real bugs and exit was 0, override returncode for downstream logic
        effective_returncode = returncode
        if log_check.override_status and returncode == 0:
            effective_returncode = 1
            logger.warning(
                f"[log_checker] {agent_key}: exit code 0 overridden to failure "
                f"— {log_check.summary_line()}"
            )

        # Step 1b: a run that declared it had NOTHING to do (core.run_health
        # NOOP_MARKER) is recorded without a model call — but only for an agent
        # allowed to say so, only on exit 0, and only when the log checker
        # found nothing. A 15-minute poll is mostly empty, and an LLM review of
        # each empty run was a model call per poll to say "nothing happened".
        from core.run_health import is_noop_run
        if is_noop_run(agent_key, stdout, returncode) and not log_check.bugs:
            review = {
                "status": "success",
                "headline": "Nothing to do this run",
                "key_findings": [],
                "action_required": False,
                "action_items": [],
                "risk_level": "low",
                "full_summary": "The run reported nothing to do (no-op marker); "
                                "not reviewed by the model.",
                "reviewed_by": "noop_marker",
            }
            review["approved"] = self._determine_approval(review, returncode)
            self._save_review(run_id, review)
            return review

        # Step 1c: an agent with nothing configured to work on (core.run_health
        # NOT_CONFIGURED_MARKER) is neither a success nor a failure. Recorded as
        # its own status without a model call, so the tile is grey and says why.
        from core.run_health import NOT_CONFIGURED_STATUS, not_configured_reason
        reason = not_configured_reason(stdout, returncode)
        if reason and not log_check.bugs:
            review = {
                "status": NOT_CONFIGURED_STATUS,
                "headline": f"Not configured: {reason}",
                "key_findings": [],
                "action_required": False,
                "action_items": [],
                "risk_level": "low",
                "full_summary": "The agent reported that it has nothing configured to "
                                f"work on ({reason}); it did no work. Not reviewed by the model.",
                "reviewed_by": "not_configured_marker",
            }
            review["approved"] = self._determine_approval(review, returncode)
            self._save_review(run_id, review)
            return review

        # Step 2: try LLM review (passes effective returncode so LLM knows we flagged bugs)
        if self.llm and self.llm.is_available():
            try:
                # Reset the audit capture so a stale audit from a PRIOR run is
                # never persisted under this run_id if the try block throws
                # before review_output() runs (prompt assembly below).
                if hasattr(self.llm, "_last_review_audit"):
                    self.llm._last_review_audit = None
                log_note = ""
                if log_check.has_real_bugs:
                    log_note = (
                        f"\n\n[LOG CHECKER PRE-SCAN] Detected {log_check.summary_line()}. "
                        + ("\n".join(f"  - {b.description}: {b.line[:100]}"
                                     for b in log_check.bugs[:5]))
                    )
                agent_output = (
                    f"Agent: {agent_name}\nReturn code: {effective_returncode}\n"
                    f"Duration: {duration_seconds:.1f}s\nOutput:\n{stdout}\nErrors:\n{stderr}"
                    + log_note
                )
                simple = self.llm.review_output(agent_output)
                # A reply that is not a dict with an "approved" key is not a
                # verdict. Raise so the rule engine decides, instead of
                # storing "failure" (or worse, "success") on a guess.
                if not isinstance(simple, dict) or "approved" not in simple:
                    raise ValueError(
                        f"LLM review returned no 'approved' verdict: {str(simple)[:200]}"
                    )
                review = {
                    "status": "success" if simple.get("approved") else "failure",
                    "headline": simple.get("notes", "")[:120],
                    "key_findings": log_check.as_findings(),
                    "action_required": not simple.get("approved", True),
                    "action_items": [],
                    "risk_level": "low" if simple.get("approved") else "high",
                    "full_summary": simple.get("notes", ""),
                }
                # Escalate status if log checker found real bugs
                if log_check.override_status and review["status"] == "success":
                    review["status"] = log_check.override_status
                    review["risk_level"] = "high" if log_check.critical_count > 0 else "medium"
                review["reviewed_by"] = "llm+log_checker"
                self._clamp_to_exit_code(review, agent_key, returncode,
                                         usage_error=is_usage_error(returncode, stdout, stderr),
                                         hard_failure=log_check.critical_count > 0)
                review["approved"] = self._determine_approval(review, effective_returncode)
                logger.info(f"LLM reviewed {agent_key}: {review['status']} — {review['headline']}")
                self._save_review(run_id, review)
                self._save_llm_audit(run_id)
                return review
            except Exception as e:
                logger.warning(f"LLM review failed for {agent_key}: {e}. Using rule engine.")
                self._save_llm_audit(run_id)

        # Step 3: rule-based fallback — inject log checker findings
        review = self._rule_based_review(agent_key, agent_name, stdout, stderr,
                                          effective_returncode, duration_seconds)
        if log_check.bugs:
            review["key_findings"] = log_check.as_findings() + review["key_findings"]
        if log_check.override_status and review["status"] == "success":
            review["status"] = log_check.override_status
            review["risk_level"] = "high" if log_check.critical_count > 0 else "medium"
            review["action_items"].append("Log checker detected real errors despite exit code 0 — review output")
        review["reviewed_by"] = "rule_engine+log_checker"
        self._clamp_to_exit_code(review, agent_key, returncode,
                                 usage_error=is_usage_error(returncode, stdout, stderr),
                                 hard_failure=log_check.critical_count > 0)
        review["approved"] = self._determine_approval(review, effective_returncode)
        self._save_review(run_id, review)
        return review

    # ── Approval logic ─────────────────────────────────────────────────────────

    @staticmethod
    def _clamp_to_exit_code(review: dict, agent_key: str, returncode: int, *,
                            usage_error: bool = False,
                            hard_failure: bool = False) -> dict:
        """The exit code bounds the verdict (hardening plan D4) — in BOTH directions.

        The LLM sees stdout and may call a run it likes "approved", but a
        non-zero code the agent's contract calls red can never be stored as
        success, and a yellow one never better than warning. 111 infra_check
        runs with rc=2 were stored as success before this clamp.

        A yellow code is also never WORSE than warning on the reviewer's opinion
        alone. Exit 2 is the agent saying "I finished, and here is what was
        incomplete"; a reviewer asked whether the output "looks correct and
        complete" answers no, and that stored every degraded run as
        failure/high — which blocks the agents behind it through
        ``can_proceed``. Only the log checker finding a critical error
        (``hard_failure``) keeps it a failure. An argparse usage error also
        exits 2 and is red: that run never started.
        """
        if returncode == 0:
            return review
        colour = "red" if usage_error else contract_for(agent_key).colour(returncode)
        note = f"Exit code {returncode} bounds the verdict ({colour})"
        if colour == "yellow":
            if review.get("status") == "success" or (
                    review.get("status") == "failure" and not hard_failure):
                review["status"] = "warning"
                review["risk_level"] = "medium"
                review["action_required"] = True
                review.setdefault("key_findings", []).append(note)
        else:
            if review.get("status") != "failure":
                review["status"] = "failure"
                review["risk_level"] = "high"
                review["action_required"] = True
                review.setdefault("action_items", []).append(
                    f"{note}: check the run log")
                review.setdefault("key_findings", []).append(note)
        return review

    def _determine_approval(self, review: dict, returncode: int) -> bool:
        """Auto-approve if clean exit and low/medium risk; flag otherwise."""
        if returncode != 0:
            return False
        if review.get("risk_level") == "high":
            return False
        if review.get("action_required") and review.get("action_items"):
            return False  # needs human eyes
        return True

    def can_proceed(self, upstream_review: dict, downstream_agent: str) -> tuple[bool, str]:
        """
        Decide whether a downstream agent can run given the upstream review.
        Returns (can_proceed, reason).
        """
        if upstream_review.get("status") == "failure":
            return False, (
                f"Upstream step failed (risk={upstream_review.get('risk_level', '?')}). "
                f"Headline: {upstream_review.get('headline', '')}. "
                f"Fix before running {downstream_agent}."
            )
        if upstream_review.get("status") == "partial" and \
                upstream_review.get("risk_level") == "high":
            return False, (
                f"Upstream step partially succeeded with high risk. "
                f"Review before running {downstream_agent}."
            )
        return True, "Upstream step passed review."

    # ── Rule-based review (no LLM) ──────────────────────────────────────────

    def _rule_based_review(self, agent_key: str, agent_name: str,
                            stdout: str, stderr: str, returncode: int,
                            duration_seconds: float) -> dict:
        """Simple heuristic-based review when LLM is unavailable."""
        stdout_lower = stdout.lower()
        stderr_lower = stderr.lower()

        findings = []
        action_items = []
        status = "success" if returncode == 0 else "failure"
        risk = "low"

        # Check for common error patterns
        if returncode != 0:
            status = "failure"
            risk = "high"
            findings.append(f"Script exited with code {returncode}")
            action_items.append("Check logs for error details")

        # Warnings in stdout
        warn_count = stdout_lower.count("warning")
        if warn_count > 0:
            findings.append(f"{warn_count} warning(s) in output")
            if warn_count > 3:
                risk = "medium"

        # Unmatched / open items (AR checker specific)
        if "unmatched" in stdout_lower:
            import re
            m = re.search(r"unmatched[:\s]+(\d+)", stdout_lower)
            if m and int(m.group(1)) > 0:
                findings.append(f"{m.group(1)} unmatched invoices")
                risk = "medium"
                action_items.append("Review unmatched invoices in AR report")

        # Renamed files count
        if "renamed:" in stdout_lower:
            import re
            m = re.search(r"renamed:\s*(\d+)", stdout_lower)
            if m:
                findings.append(f"{m.group(1)} files renamed")

        # Email sent/drafted
        if "draft" in stdout_lower:
            findings.append("Gmail draft(s) created — review before sending")
        elif "sent" in stdout_lower and "email" in stdout_lower:
            findings.append("Email(s) sent")

        # Deficit in cash management. "No shortfall" / "0 deficits" are the
        # all-clear lines, not a deficit: parse the amount, not the word.
        if _reports_deficit(stdout_lower):
            risk = "high"
            findings.append("Cash deficit detected")
            action_items.append("Review cash management report — deficit detected")

        if not findings:
            findings.append(f"Agent completed in {duration_seconds:.0f}s")

        headline = (
            f"{agent_name}: {status}"
            + (f" — {findings[0]}" if findings else "")
        )[:80]

        return {
            "status": status,
            "headline": headline,
            "key_findings": findings,
            "action_required": bool(action_items),
            "action_items": action_items,
            "risk_level": risk,
            "full_summary": (
                f"{agent_name} {'completed successfully' if returncode == 0 else 'FAILED'} "
                f"in {duration_seconds:.0f}s. "
                + (" ".join(findings[:3]))
            )
        }

    # ── Persistence ────────────────────────────────────────────────────────────

    def _save_review(self, run_id: int, review: dict):
        """Persist the review back into the run history."""
        try:
            self.history.update_review(run_id, review)
        except Exception as e:
            logger.error(f"Could not save review to DB: {e}")

    def _save_llm_audit(self, run_id: int):
        """Persist the raw prompt/response behind this run's LLM review, if any
        LLM call was actually made (review_output() populates this — see
        core/llm_client.py — even on failure, so a failed call is still
        audited before falling back to the rule engine)."""
        audit = getattr(self.llm, "_last_review_audit", None)
        if not audit:
            return
        try:
            log_llm_audit(
                call_site="supervisor.review_output",
                run_id=run_id,
                model=audit.get("model"),
                prompt=audit.get("prompt"),
                response=audit.get("raw_response"),
                latency_ms=audit.get("latency_ms"),
                error=audit.get("error"),
            )
        except Exception as e:
            logger.error(f"Could not save LLM audit to DB: {e}")

    # ── Reporting ──────────────────────────────────────────────────────────────

    def format_review_for_console(self, review: dict) -> str:
        """Return a nicely formatted review for terminal output."""
        STATUS_ICONS = {
            "success": "✅", "warning": "⚠️", "failure": "❌",
            "partial": "🟡"
        }
        RISK_ICONS = {"low": "🟢", "medium": "🟡", "high": "🔴"}

        icon = STATUS_ICONS.get(review["status"], "?")
        risk_icon = RISK_ICONS.get(review["risk_level"], "?")
        reviewed_by = review.get("reviewed_by", "?")
        lines = [
            f"\n{'─'*60}",
            f"  {icon}  {review['headline']}",
            f"  Risk: {risk_icon} {review['risk_level'].upper()}  |  "
            f"Reviewed by: {reviewed_by}",
        ]
        if review.get("key_findings"):
            lines.append("\n  Findings:")
            for f in review["key_findings"]:
                lines.append(f"    • {f}")
        if review.get("action_items"):
            lines.append("\n  Action required:")
            for a in review["action_items"]:
                lines.append(f"    → {a}")
        if review.get("full_summary"):
            lines.append(f"\n  {review['full_summary']}")
        lines.append("─"*60)
        return "\n".join(lines)