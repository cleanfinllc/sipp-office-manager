"""
core/llm_audit.py — LLM audit trail for Router.classify_intent and
Supervisor.review_output.

Both are single-shot LLM calls whose only output was previously a derived
verdict (routing_log.reasoning / runs.risk_level) — the exact prompt sent and
the raw response received were discarded after use, so a routing decision or
a HIGH-risk verdict could not be reconstructed after the fact, only re-derived
from the deterministic code that mapped the verdict. This module is the sole
writer for llm_audit_log.

Secrets are redacted before persistence (see _redact) so the audit trail never
stores credentials that happened to appear in a prompt or response.
"""
from __future__ import annotations

import re
import structlog
from datetime import datetime

from db.connection import get_connection, is_unavailable_error

logger = structlog.get_logger(__name__)

# Sized relative to (not reusing) the runs.stdout_tail(2000)/stderr_tail(500)
# precedent — these are new fields with no prior pinning, purely to bound row
# growth against a Supervisor prompt that embeds the agent's full stdout/stderr.
PROMPT_MAX_CHARS = 4000
RESPONSE_MAX_CHARS = 2000

# gitleaks-style secret patterns plus common assignment forms. Applied to every
# audit payload so a credential that appears in a prompt or response is never
# persisted. Over-redaction is acceptable here — the audit trail is for
# reconstructing a decision, not for preserving secrets.
_REDACT_PATTERNS = [
    # assignment forms: api_key=..., password: ..., token = "..." etc.
    re.compile(r"(?i)(api[_-]?key|apikey|secret|token|password|passwd|pwd)"
               r"\s*[=:]\s*['\"]?[^\s'\"&,;]+"),
    # Google API key
    re.compile(r"(?i)AIza[0-9A-Za-z_\-]{20,}"),
    # GitHub PAT (classic + fine-grained)
    re.compile(r"(?i)ghp_[0-9A-Za-z]{20,}"),
    re.compile(r"(?i)github_pat_[0-9A-Za-z_]{20,}"),
    # OpenAI / Anthropic style
    re.compile(r"(?i)sk-[0-9A-Za-z]{20,}"),
    re.compile(r"(?i)sk-ant-[0-9A-Za-z\-]{20,}"),
    # AWS access key id
    re.compile(r"(?i)AKIA[0-9A-Z]{16}"),
    # Slack bot/user/app token
    re.compile(r"(?i)xox[baprs]-[0-9A-Za-z\-]{10,}"),
    # private key block header (the whole block is sensitive)
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def _redact(text: str | None) -> str | None:
    """Replace credential-looking substrings with [REDACTED]. Never raises."""
    if not text:
        return text
    for pat in _REDACT_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text


def _truncate_head_tail(text: str, max_chars: int) -> str:
    """Keep the first and last halves of an oversized audit payload so both the
    instruction preamble (what was asked) and the tail survive, joined by a
    marker. The old `text[-max_chars:]` kept only the tail and discarded the
    preamble."""
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    head = text[:half]
    tail = text[-half:]
    return f"{head}\n…[truncated {len(text) - max_chars} chars]…\n{tail}"


def log_llm_audit(
    call_site: str,
    model: str | None,
    prompt: str | None,
    response: str | None,
    latency_ms: int | None,
    error: str | None = None,
    run_id: int | None = None,
    routing_log_id: int | None = None,
) -> int | None:
    """Insert one llm_audit_log row. Never raises — a broken audit write must
    not break routing or review.

    call_site: 'router.classify_intent' | 'supervisor.review_output'
    Exactly one of run_id / routing_log_id is expected to identify the caller
    (the schema's CHECK constraint requires at least one); a call with
    neither is dropped here rather than left to fail the INSERT.
    """
    if run_id is None and routing_log_id is None:
        logger.warning(
            "log_llm_audit: no run_id or routing_log_id given, skipping (call_site=%s)",
            call_site,
        )
        return None
    # Redact credentials, then keep head+tail so both the instruction preamble
    # and the tail survive (the old tail-only slice discarded what was asked).
    prompt = _truncate_head_tail(_redact(prompt) or "", PROMPT_MAX_CHARS)
    response = _truncate_head_tail(_redact(response) or "", RESPONSE_MAX_CHARS)
    try:
        with get_connection("office_manager") as conn:
            cur = conn.execute(
                """INSERT INTO llm_audit_log
                   (call_site, run_id, routing_log_id, model, prompt, response,
                    latency_ms, error, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   RETURNING id""",
                (
                    call_site,
                    run_id,
                    routing_log_id,
                    model,
                    prompt,
                    response,
                    latency_ms,
                    error,
                    datetime.now().isoformat(),
                ),
            )
            row = cur.fetchone()
            return row["id"] if row else None
    except Exception as exc:
        # Same policy as log_ae_query: absent database is routine and quiet,
        # a broken write is a defect and keeps its traceback.
        if is_unavailable_error(exc):
            logger.warning(
                "llm_audit_log skipped (call_site=%s): no database available (%s)",
                call_site, exc.__class__.__name__,
            )
        else:
            logger.exception("log_llm_audit failed (call_site=%s)", call_site)
        return None
