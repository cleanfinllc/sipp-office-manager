"""
Shared Gemini helper for agent scripts.

Thin wrapper around core/llm_client.py — all model configuration comes from
config/llm.json (gemini_model key). Functions degrade gracefully — return None
if GEMINI_API_KEY is not set or the call fails.

Usage:
    from core.gemini_helper import call_gemini_json, call_gemini_text

    result = call_gemini_json(system="You extract invoices...", user=pdf_text)
    text   = call_gemini_text(system="You classify...",       user=excerpt)
"""

from __future__ import annotations

import structlog
import sys
import threading
import time
from pathlib import Path
from typing import Optional

logger = structlog.get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_llm_client = None
_model_lock = threading.Lock()  # guards per-call model override on the shared client

def _get_client():
    global _llm_client
    if _llm_client is not None:
        return _llm_client
    try:
        from core.llm_client import LLMClient
        c = LLMClient()
        if c.is_available():
            _llm_client = c
    except Exception as exc:
        logger.debug("LLMClient unavailable — LLM calls will be skipped: %s", exc)
    return _llm_client

# ── Transient-error detection ──────────────────────────────────────────────────
# Retry ONLY on transient errors (5xx, rate-limit, timeout, network).
# Do NOT retry on InvalidArgument, NotFound, PermissionDenied, etc.

_TRANSIENT_MARKERS = (
    "500",        # INTERNAL
    "503",        # UNAVAILABLE
    "429",        # RESOURCE_EXHAUSTED (rate limit)
    "timeout",
    "timed out",
    "connection",
    "connectionreset",
    "temporary",
    "overloaded",
)

def _is_transient(exc: Exception) -> bool:
    """Return True if the exception looks like a transient/retriable error."""
    msg = str(exc).lower()
    # Check for google.api_core exceptions with retryable status codes
    code = getattr(getattr(exc, "code", None), "name", "") or ""
    if code in ("INTERNAL", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED"):
        return True
    return any(marker in msg for marker in _TRANSIENT_MARKERS)

def call_gemini_json(system: str, user: str, model: str | None = None,
                     retries: int = 0, backoff_seconds: float = 2.0,
                     task: str | None = None) -> Optional[dict]:
    """Call Gemini and return a parsed JSON dict. Returns None on failure.

    Args:
        model: Override the model from config/llm.json. If None, uses the default.
        task: A task name from config/llm.json "tasks" (model + thinking level
            for that kind of work). Preferred over ``model``; ignored if ``model``
            is given. None = the "default" task.
        retries: Number of retries for transient errors (default 0 = no retry).
        backoff_seconds: Base delay; doubles each retry (exponential backoff).
    """
    client = _get_client()
    if client is None:
        return None

    chosen_model = model or client._backend.model

    attempts = 1 + max(0, retries)
    for attempt in range(attempts):
        try:
            if task and not model:
                return client._call_json(system=system, user=user, task=task)
            with _model_lock:
                old = client._backend.model
                client._backend.model = chosen_model
                try:
                    return client._call_json(system=system, user=user)
                finally:
                    client._backend.model = old
        except Exception as exc:
            is_last = attempt == attempts - 1
            if is_last or not _is_transient(exc):
                logger.warning("Gemini JSON call failed: %s", exc)
                return None
            delay = backoff_seconds * (2 ** attempt)
            logger.info("Gemini JSON transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1, attempts, delay, exc)
            time.sleep(delay)
    return None

def call_gemini_text(system: str, user: str, model: str | None = None,
                     retries: int = 0, backoff_seconds: float = 2.0,
                     task: str | None = None) -> Optional[str]:
    """Call Gemini and return plain text. Returns None on failure.

    Args:
        model: Override the model from config/llm.json. If None, uses the default.
        task: A task name from config/llm.json "tasks" (model + thinking level
            for that kind of work). Preferred over ``model``; ignored if ``model``
            is given. None = the "default" task.
        retries: Number of retries for transient errors (default 0 = no retry).
        backoff_seconds: Base delay; doubles each retry (exponential backoff).
    """
    client = _get_client()
    if client is None:
        return None

    chosen_model = model or client._backend.model

    attempts = 1 + max(0, retries)
    for attempt in range(attempts):
        try:
            if task and not model:
                return client._call_text(system=system, user=user, task=task)
            with _model_lock:
                old = client._backend.model
                client._backend.model = chosen_model
                try:
                    return client._call_text(system=system, user=user)
                finally:
                    client._backend.model = old
        except Exception as exc:
            is_last = attempt == attempts - 1
            if is_last or not _is_transient(exc):
                logger.warning("Gemini text call failed: %s", exc)
                return None
            delay = backoff_seconds * (2 ** attempt)
            logger.info("Gemini text transient error (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1, attempts, delay, exc)
            time.sleep(delay)
    return None

def call_gemini_with_documents(system: str, user: str,
                               documents: list,
                               model: str | None = None,
                               task: str | None = None) -> Optional[dict]:
    """Call Gemini with whole documents — PDFs read natively, OCR included.

    documents: list of (bytes, mime_type), e.g. [(pdf_bytes, "application/pdf")].
    Returns parsed JSON dict or None on failure.
    """
    client = _get_client()
    if client is None:
        return None
    chosen_model = model or client._backend.model
    try:
        if task and not model:
            return client.call_with_documents(system=system, user=user,
                                              documents=documents, task=task)
        with _model_lock:
            old = client._backend.model
            client._backend.model = chosen_model
            try:
                return client.call_with_documents(system=system, user=user,
                                                  documents=documents)
            finally:
                client._backend.model = old
    except Exception as exc:
        logger.warning("Gemini document call failed: %s", exc)
        return None


def call_gemini_with_images(system: str, user: str,
                            image_b64_list: list[str],
                            model: str | None = None,
                            task: str | None = None) -> Optional[dict]:
    """Call Gemini with inline PNG images (base64) for scanned PDF extraction.

    Args:
        model: Override the model from config/llm.json. If None, uses the default.

    Returns parsed JSON dict or None on failure.
    """
    client = _get_client()
    if client is None:
        return None
    chosen_model = model or client._backend.model
    try:
        if task and not model:
            return client.call_with_images(system=system, user=user,
                                           image_b64_list=image_b64_list, task=task)
        with _model_lock:
            old = client._backend.model
            client._backend.model = chosen_model
            try:
                return client.call_with_images(system=system, user=user,
                                               image_b64_list=image_b64_list)
            finally:
                client._backend.model = old
    except Exception as exc:
        logger.warning("Gemini vision call failed: %s", exc)
        return None


def call_gemini_json_with_usage(system: str, user: str, task: str | None = None):
    """``call_gemini_json`` that also returns the call's token usage.

    Returns ``(result, usage)``; ``usage`` is ``{}`` when the model was
    unavailable or reported none. The backend records ``last_usage`` per call
    (thinking tokens included, billed as output); it is cleared first so a
    failed call cannot report the PREVIOUS call's numbers as its own.
    """
    client = _get_client()
    backend = None
    if client is not None:
        try:
            backend = client._resolve_backend(None, task) if task else client._backend
            backend.last_usage = {}
        except Exception:  # noqa: BLE001 - telemetry must not break the call
            backend = None
    result = call_gemini_json(system=system, user=user, task=task)
    usage = dict(getattr(backend, "last_usage", None) or {}) if backend else {}
    return result, usage
