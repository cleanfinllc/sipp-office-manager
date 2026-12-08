"""
llm-helper.py -- LLM inference helpers for O&M Manager. Wraps core/llm_client.py.

Public functions (same signatures as the legacy ollama-helper.py):
  1. parse_ae_subject(subject)          -> {action, ae_site_name, ae_device_name}
  2. analyse_vendor_reply(text)         -> {has_quote, quote_amount, is_complete, summary}
  3. resolve_site_name(raw, candidates) -> best match from candidates list (or None)

All functions degrade gracefully -- returns None / empty dict if API key is not set.
"""

import os
import sys
import structlog
from typing import Optional

logger = structlog.get_logger(__name__)

# Add project root to path so core/ is importable
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Lazy singleton
_client = None

def _get_client():
    """Return a shared LLMClient instance, or None if unavailable."""
    global _client
    if _client is not None:
        return _client
    try:
        from core.llm_client import LLMClient
        c = LLMClient()
        if c.is_available():
            _client = c
            return _client
        return None
    except Exception as exc:
        logger.debug("LLMClient not available (%s) -- falling back to regex-only logic", exc)
        return None

def parse_ae_subject(subject: str) -> Optional[dict]:
    """
    Extract action, ae_site_name, ae_device_name from an AlsoEnergy email subject.
    Returns dict or None if LLM unavailable.
    """
    client = _get_client()
    if client is None:
        return None
    try:
        return client.extract_structured(subject, {
            "action": "fault action word from subject (e.g. Faulted, Reconnected, Offline)",
            "ae_site_name": "site name as it appears in the subject line",
            "ae_device_name": "device or inverter name as it appears in the subject line",
        })
    except Exception as exc:
        logger.warning("parse_ae_subject failed: %s", exc)
        return None

def analyse_vendor_reply(text: str) -> Optional[dict]:
    """
    Analyse a vendor email reply for quotes and completion signals.
    Returns dict or None if LLM unavailable.
    """
    client = _get_client()
    if client is None:
        return None
    try:
        return client.extract_structured(text, {
            "has_quote": "true if email contains a dollar amount quote, false otherwise",
            "quote_amount": "dollar amount of the quote as a float, or null if none",
            "is_complete": "true if vendor confirms work is completed, false otherwise",
            "summary": "one-sentence summary of the vendor reply",
        })
    except Exception as exc:
        logger.warning("analyse_vendor_reply failed: %s", exc)
        return None

def resolve_site_name(raw_name: str, candidates: list,
                      fuzzy_threshold: float = 0.72) -> Optional[str]:
    """
    Resolve a raw/abbreviated site name to the best match from candidates.
    Returns matched name or None if LLM unavailable / no match found.
    """
    client = _get_client()
    if client is None:
        return None
    try:
        result = client.resolve_site_name(raw_name, candidates)
        # resolve_site_name returns original name when no match found
        return result if result in candidates else None
    except Exception as exc:
        logger.warning("resolve_site_name failed: %s", exc)
        return None

def resolve_inverter_match(incoming_name: str, site_name: str,
                           open_incidents: list) -> Optional[int]:
    """
    Use LLM to find if incoming_name refers to the same inverter as any open incident.
    open_incidents: list of dicts with incident_id, ae_inverter_name, fault_type, status.
    Returns matched incident_id or None if LLM unavailable / no match found.
    """
    client = _get_client()
    if client is None:
        return None
    try:
        return client.match_open_incident(incoming_name, site_name, open_incidents)
    except Exception as exc:
        logger.warning("resolve_inverter_match failed: %s", exc)
        return None
