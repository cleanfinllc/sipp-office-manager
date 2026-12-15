"""
Centralised structlog configuration.

Call ``configure_logging()`` exactly once per process, as early as possible
(before any module creates a logger).  After that, every module gets its
logger with::

    import structlog
    logger = structlog.get_logger(__name__)

Output format is selected automatically:
- JSON  →  any recognised cloud runtime OR ``LOG_FORMAT=json``
- Console (coloured)  →  all other cases (local dev, tests)

Supported cloud runtimes (auto-detected via environment variables):
  GCP Cloud Run service  →  ``K_SERVICE``
  GCP Cloud Run job      →  ``CLOUD_RUN_JOB``
  AWS ECS / Fargate      →  ``ECS_CONTAINER_METADATA_URI_V4``
  AWS Lambda / ECS EC2   →  ``AWS_EXECUTION_ENV``

JSON field conventions (compatible with all major cloud log platforms):
  ``severity``  —  GCP Cloud Logging native severity (mapped from ``level``)
  ``message``   —  log text (mapped from structlog's ``event`` key);
                   GCP Cloud Logging and AWS CloudWatch Insights both parse
                   ``message`` as the primary log body
"""
from __future__ import annotations

import logging
import os
import re
import sys

import structlog

from core.cloud_runtime import on_cloud

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from captured subprocess output.

    ``_want_colors()`` stops *our* agents emitting them, but the dashboard
    renders whatever a child process wrote into a ``<pre>``, and a child may
    still be a stale image or a third-party library that colours
    unconditionally. Cheap belt-and-braces at the point of display.
    """
    return _ANSI_RE.sub("", text or "")


def _bind_cloud_trace(trace_header: str | None) -> None:
    """Bind the Cloud Trace resource name into structlog contextvars.

    Cloud Run / load-balancer request logs carry ``X-Cloud-Trace-Context``
    shaped ``<trace-id>/<span-id>;o=<options>``. Binding
    ``logging.googleapis.com/trace`` (and ``spanId``) makes Cloud Logging join
    every app log line with the request-log entry that caused it — the exact
    join the autonomous harness uses to tie a browser click to the backend
    stack trace. No-op when the header is absent (local dev, non-GCP runtimes)
    or the tenant project id cannot be resolved.
    """
    if not trace_header:
        return
    trace_id, sep, rest = trace_header.partition("/")
    if not sep or not trace_id:
        return
    span_id = rest.split(";", 1)[0]
    project_id = ""
    try:
        from core.config_loader import tenant_project_id
        project_id = tenant_project_id() or ""
    except Exception:
        return
    if not project_id:
        return
    trace_ctx: dict[str, str] = {
        "logging.googleapis.com/trace": f"projects/{project_id}/traces/{trace_id}",
    }
    if span_id:
        trace_ctx["logging.googleapis.com/spanId"] = span_id
    structlog.contextvars.bind_contextvars(**trace_ctx)


def _want_colors() -> bool:
    """True only for an interactive terminal.

    ``NO_COLOR`` (the de-facto standard) and ``FORCE_COLOR`` override the
    detection in either direction; FORCE_COLOR exists so a developer tailing
    ``docker compose logs`` can still get colour if they want it.
    """
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    try:
        return sys.stdout.isatty()
    except Exception:
        # A stream replaced by something without isatty() is not a terminal.
        return False


def configure_logging() -> None:
    """Configure structlog + stdlib root logger.  Safe to call multiple times."""
    log_level = getattr(
        logging,
        os.environ.get("LOG_LEVEL", "INFO").upper(),
        logging.INFO,
    )
    # Detect any recognised cloud runtime; LOG_FORMAT=json is the manual
    # override. The signal list lives in core/cloud_runtime.py — this copy
    # and local_overlay's drifted apart once already (the K_JOB fiction,
    # masked here because Pulumi also sets LOG_FORMAT=json on every job).
    use_json = on_cloud() or os.environ.get("LOG_FORMAT", "") == "json"

    shared_processors: list = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.ExceptionRenderer(),
    ]

    if use_json:
        def _gcp_severity(
            _logger: object, _method: str, event_dict: dict
        ) -> dict:
            # 'level' → 'severity': GCP Cloud Logging parses this field natively.
            event_dict["severity"] = event_dict.pop("level", "INFO").upper()
            return event_dict

        def _rename_event(
            _logger: object, _method: str, event_dict: dict
        ) -> dict:
            # 'event' → 'message': both GCP Cloud Logging and AWS CloudWatch
            # Insights use 'message' as the primary log-text field.
            event_dict["message"] = event_dict.pop("event", "")
            return event_dict

        final_processors = [
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            _gcp_severity,
            _rename_event,
            structlog.processors.JSONRenderer(),
        ]
    else:
        # Colour only when stdout is a real terminal. structlog's ConsoleRenderer
        # defaults to colors=True unconditionally (26.x), so a piped child process
        # still emitted SGR escapes — and the dashboard runs every agent with
        # capture_output=True and renders the result into a <pre>. The AP Tools
        # page showed raw "\x1b[2m\x1b[32m..." across its whole output box.
        # Fixing it here rather than stripping downstream keeps log files,
        # container logs, the run popup and the AP box all clean from one place.
        final_processors = [
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.dev.ConsoleRenderer(colors=_want_colors()),
        ]

    structlog.configure(
        processors=shared_processors + [
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=final_processors,
    )

    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(log_level)

    # Suppress noisy third-party loggers regardless of root level.
    for _name in ("werkzeug", "httpx", "httpcore", "urllib3", "apscheduler"):
        logging.getLogger(_name).setLevel(logging.WARNING)
