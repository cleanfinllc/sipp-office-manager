"""
Office Manager — Router
===============================
Maps LLM routing decisions to actual agent executions.
Handles keyword fallback when LLM is unavailable.
"""

from __future__ import annotations

import re

import structlog

logger = structlog.get_logger(__name__)

# ── Confirmation detection ────────────────────────────────────────────────────
# Short acknowledgements that should NEVER be saved as routing examples — they
# are conversational noise that poisons the RAG store if mis-classified.
# Word-set approach: whole-message match OR ≤3 words containing a confirmation
# token. Negatives (no, nope, nah, maybe) are intentionally EXCLUDED — "no" is
# not a confirmation.
#
# C-3 (kimi-k3 C4): the old single CONFIRMATION_WORDS set mixed single tokens
# with multi-word phrases that could never match the token branch ("go ahead",
# "do it" only ever worked via whole-message equality). Split into
# CONFIRMATION_TOKENS (single words for the token branch) and
# CONFIRMATION_PHRASES (multi-word, matched whole-message or as a substring of
# a SHORT message, so "ok do it now" is handled). CONFIRMATION_WORDS remains
# the union for backward-compatible imports.
CONFIRMATION_TOKENS = frozenset({
    "yes", "y", "ok", "okay", "sure", "yep", "yeah", "yup", "k", "kk",
    "go", "please", "continue", "proceed", "great", "thanks", "thank",
    "correct", "right", "confirmed", "affirmative",
})
CONFIRMATION_PHRASES = frozenset({
    "go ahead", "do it", "please do", "sounds good",
    "ok do it", "yes please", "thank you",
})
CONFIRMATION_WORDS = CONFIRMATION_TOKENS | CONFIRMATION_PHRASES

# Phrases only count inside genuinely short conversational messages — a longer
# instruction like "please do the ar check" must never read as a confirmation.
_MAX_PHRASE_MSG_WORDS = 4

def is_confirmation_message(msg: str) -> bool:
    """Return True if *msg* is a short conversational acknowledgement.

    Uses word-set matching: whole-message phrase match, ≤3 words containing a
    confirmation token, or a multi-word phrase appearing in a ≤4-word message
    ("ok do it now" → True). Avoids false positives like
    "yes, run the AR check for the last 3 months" being mis-classified.
    """
    if not msg:
        return False
    norm = msg.strip().lower().rstrip(".!? ")
    if norm in CONFIRMATION_PHRASES:
        return True
    words = norm.split()
    if len(words) <= 3 and set(words) & CONFIRMATION_TOKENS:
        return True
    if len(words) <= _MAX_PHRASE_MSG_WORDS:
        for phrase in CONFIRMATION_PHRASES:
            if phrase in norm:
                return True
    return False

# Keyword-based fallback routing (used when LLM is unavailable)
KEYWORD_MAP = {
    "file_renamer": [
        "rename", "pdf", "ocr", "file naming", "document naming",
        "rename workflow", "rename files", "process documents"
    ],
    "ar_checker": [
        "ar", "accounts receivable", "reconcil", "invoice check",
        "ppa match", "qbo", "quickbooks", "open invoice", "payment match",
        "ar report", "ar check"
    ],
    "bank_downloader": [
        "bank statement", "download statement", "statement download",
        "download bank", "bank download"
    ],
    "cash_management": [
        "cash", "balance", "surplus", "deficit", "shortfall",
        "lease payment", "25th", "cash analysis", "fund check"
    ],
    "ppa_invoicing": [
        "invoic", "ppa invoice", "send invoice", "monthly invoice",
        "uptime report", "invoice pipeline", "billing", "2nd of"
    ],
    "om_manager": [
        "o&m", "operations", "maintenance", "alsoenergy",
        "dispatch", "vendor", "weekly report",
        "site monitoring", "incident",
        "project site", "solar project"
        # NOTE: generic data-question words ("llc", "company", "portfolio")
        # deliberately absent — they routed questions like "list the 8 LLCs"
        # into real pipeline runs when the LLM was down (2026-06-12).
    ],
    "ae_live": [
        "underperform", "non-performing", "inverter matrix", "live alert",
        "current output", "right now", "today's production", "current status",
        "open tickets", "outstanding issues", "fleet health", "capacity factor",
        "inverter", "alert",
    ],
    "ap_checker": [
        "ap", "accounts payable", "ap check", "ap checker",
        "invoice inbox", "pay invoice", "vendor invoice",
        "file invoice", "payable", "unpaid invoice"
    ],
}

# Intent category (core/llm_client.py::LLMClient._INTENT_CATEGORIES) -> agent
# key. Explicit on purpose: `run_invoicing` names the PPA pipeline but its
# agent is `ppa_invoicing`, and the old suffix-matching could never connect
# them, so the documented example ("send PPA invoices this month") routed to no
# agent and exited 0. tests/unit/test_router_intent_map.py derives every run_*
# category from the LLM client and fails when one is missing here.
INTENT_TO_AGENT: dict[str, str] = {
    "run_ar_checker": "ar_checker",
    "run_ap_checker": "ap_checker",
    "run_om_manager": "om_manager",
    "run_invoicing": "ppa_invoicing",
    "run_cash_management": "cash_management",
    "run_bank_downloader": "bank_downloader",
    "run_file_renamer": "file_renamer",
}

# Intents answered by core/orchestrator (lookups, recipes, gated actions) —
# mirrored by core.orchestrator.service.ORCHESTRATOR_INTENTS (pinned by a test).
ORCHESTRATOR_INTENTS = ("lookup_invoice", "site_performance", "ticket_status", "orchestrate")

# Free text cannot carry flags: `parameters` is always {} for a routed request.
PARAMETERS_IGNORED_NOTE = (
    "Parameters written in free text are ignored — pass flags explicitly, "
    "e.g. `run ar_checker --months 3`."
)

# Confidence of the intent -> agent MAPPING (the LLM call returns a category
# from a closed enum and no probability). An exact category is 1.0; anything
# resolved by fuzzy fallback is weaker. This replaces a hardcoded 0.9 that made
# the CLI's confidence floor unreachable.
CONFIDENCE_EXACT_INTENT = 1.0
CONFIDENCE_FUZZY_INTENT = 0.6


class Router:
    """
    Routes user requests to correct agent(s).
    Uses LLM when available; falls back to keyword matching.
    """

    def __init__(self, llm_client, agent_registry: dict):
        self.llm = llm_client
        self.agents = agent_registry  # from office-config.json["agents"]

    # C-1: stable priority for keyword tie-breaks — a tie must resolve to a
    # SINGLE deterministic winner (highest score, then this order), never to
    # every tied agent in dict order.
    _TIE_PRIORITY = (
        "ae_live", "ar_checker", "ap_checker", "om_manager", "ppa_invoicing",
        "cash_management", "bank_downloader", "file_renamer",
    )
    # ── Public interface ───────────────────────────────────────────────────────

    def route(self, user_request: str, history: list | None = None) -> dict:
        """
        Determine which agent(s) should handle request.

        Returns:
        {
          "agents": ["agent_key", ...],
          "intent": str,
          "parameters": dict,
          "confidence": float,
          "source": "gemini" | "keyword" | "none",
          "reasoning": str,
          "requires_clarification": bool,
          "clarification_question": str,
          "llm_audit": dict | None   # prompt/response/model/latency, or None off the LLM path
        }
        """
        if self.llm and self.llm.is_available():
            try:
                intent = self.llm.classify_intent(user_request, history=history or [])

                # RAG: save routing example for future retrieval (non-blocking)
                # Skip confirmations and very short messages — they poison the RAG store
                if not is_confirmation_message(user_request) and len(user_request.split()) >= 4:
                    try:
                        self.llm.save_routing_example(user_request, intent)
                    except Exception:
                        pass

                agents = self._intent_to_agents(intent)
                audit = getattr(self.llm, "_last_intent_audit", None)
                if not agents:
                    confidence = 0.0
                elif intent in INTENT_TO_AGENT or intent in self.agents:
                    confidence = CONFIDENCE_EXACT_INTENT
                else:
                    confidence = CONFIDENCE_FUZZY_INTENT
                return {
                    "agents": agents,
                    "intent": intent,
                    "parameters": {},
                    "confidence": confidence,
                    "source": "llm",
                    "reasoning": (audit or {}).get("reasoning", "") or "",
                    "requires_clarification": False,
                    "clarification_question": "",
                    # Full prompt/response/model/latency behind this decision,
                    # for core.llm_audit.log_llm_audit — None when classify_intent
                    # resolved via the confirmation short-circuit (no LLM call).
                    "llm_audit": audit,
                }
            except Exception as e:
                logger.warning(f"LLM routing failed, falling back to keywords: {e}")

        # Keyword fallback
        return self._keyword_route(user_request)

    def route_by_schedule(self, day_of_month: int, hour: int,
                          day_of_week: str = "") -> list[str]:
        """
        Return agent keys whose schedule matches current time slot.
        Used by scheduler to auto-trigger agents.
        """
        triggered = []
        for key, cfg in self.agents.items():
            sched = cfg.get("schedule")
            if not sched:
                continue
            if sched.get("daily") and sched.get("hour", 0) == hour:
                triggered.append(key)
            elif sched.get("day_of_month") == day_of_month and sched.get("hour", 0) == hour:
                triggered.append(key)
            elif (sched.get("day_of_week") and day_of_week and
                  sched["day_of_week"].lower() == day_of_week.lower() and
                  sched.get("hour", 0) == hour):
                triggered.append(key)
        return triggered

    def describe_schedule(self) -> list[dict]:
        """Return human-readable schedule for all agents."""
        rows = []
        for key, cfg in self.agents.items():
            sched = cfg.get("schedule")
            if sched:
                rows.append({
                    "agent": cfg["name"],
                    "key": key,
                    "schedule": sched.get("description", str(sched))
                })
        return rows

    # ── Keyword fallback ───────────────────────────────────────────────────────

    # Keyword routing only dispatches an agent when the request is clearly
    # imperative. Without the LLM, a data question ("list the 8 LLCs") must
    # never trigger a side-effectful pipeline run — ask for clarification
    # instead.
    ACTION_VERBS = (
        "run", "rerun", "re-run", "execute", "start", "trigger", "launch",
        "kick off", "process", "download", "send", "scan", "check", "fetch",
        "rebuild", "refresh", "dispatch",
    )

    @classmethod
    def _is_imperative(cls, request: str) -> bool:
        words = set(request.lower().replace(",", " ").split())
        return any(" " in v and v in request.lower() or v in words
                   for v in cls.ACTION_VERBS)

    def _keyword_route(self, request: str) -> dict:
        lower = request.lower()
        scores: dict[str, int] = {}

        def _kw_hits(kw: str) -> bool:
            """Boundary-aware keyword matching (kimi-k3 C2).

            Keywords that are short standalone tokens ("ar", "ap") match on
            strict word boundaries — "ap" must not match "approve", "ar" must
            not match "are". Longer keywords (which include stems like
            "invoic" or "reconcil") match at a leading word boundary so
            inflections still hit ("invoic" → "invoicing").
            """
            if len(kw) <= 2:
                return bool(re.search(r"\b" + re.escape(kw) + r"\b", lower))
            return bool(re.search(r"\b" + re.escape(kw), lower))

        for agent_key, keywords in KEYWORD_MAP.items():
            # Allow ae_live even though it's not a registered agent
            if agent_key != "ae_live" and agent_key not in self.agents:
                continue
            score = sum(1 for kw in keywords if _kw_hits(kw.lower()))
            if score > 0:
                scores[agent_key] = score

        if not scores:
            return {
                "agents": [],
                "intent": request,
                "parameters": {},
                "confidence": 0.0,
                "source": "keyword",
                "reasoning": "No matching keywords found.",
                "requires_clarification": True,
                "clarification_question": (
                    "I couldn't determine which tool to use. Could you specify: "
                    "rename files, AR check, bank download, cash management, "
                    "invoicing, or O&M report?"
                )
            }

        # Sort by score descending; ties break to ONE deterministic winner via
        # the stable priority order (C-1), so the same request always routes
        # the same way and never dispatches a pile of tied agents.
        top_score = max(scores.values())
        tied = [k for k, s in scores.items() if s == top_score]
        winner = min(
            tied,
            key=lambda k: self._TIE_PRIORITY.index(k)
            if k in self._TIE_PRIORITY else len(self._TIE_PRIORITY),
        )
        top_agents = [winner]

        # Special: if ae_live wins keyword match, return it as intent
        top_intent = request
        if top_agents and top_agents[0] == "ae_live":
            top_intent = "ae_live"

        # Non-imperative request + no LLM → never run agents on a hunch
        # (ae_live is read-only chat, so it stays allowed)
        if top_intent != "ae_live" and not self._is_imperative(request):
            return {
                "agents": [],
                "intent": request,
                "parameters": {},
                "confidence": 0.0,
                "source": "keyword",
                "reasoning": (
                    f"Keyword match {scores} suppressed: request is "
                    "not imperative and the LLM router is unavailable."
                ),
                "requires_clarification": True,
                "clarification_question": (
                    "The AI router is unavailable, so I won't run an agent for a "
                    "question. If you want an action, phrase it explicitly, e.g. "
                    "'run the AR check' or 'run om_manager'."
                ),
            }

        return {
            "agents": [a for a in top_agents if a != "ae_live"],
            "intent": top_intent,
            "parameters": {},
            "confidence": min(0.5 + top_score * 0.1, 0.85),
            "source": "keyword",
            "reasoning": f"Keyword match: {scores}",
            "requires_clarification": False,
            "clarification_question": ""
        }

    # ── Intent → agent mapping ─────────────────────────────────────────────────

    def _intent_to_agents(self, intent: str) -> list[str]:
        """Map an intent string from classify_intent() to agent registry keys."""
        # Data-analysis intents → no agent; handled by DuckDB analyst
        if intent.startswith("analyze_") or intent == "data_question":
            return []
        # Live AE chat (PowerTrack MCP + Gemini ReAct agent) → no agent
        if intent == "ae_live":
            return []
        # Orchestrator intents (core/orchestrator) → no agent. Explicit, because
        # the keyword fallback below would map "lookup_invoice" onto
        # ppa_invoicing via "invoic" and show a pipeline-run card.
        if intent in ORCHESTRATOR_INTENTS:
            return []
        # Explicit intent category -> agent (see INTENT_TO_AGENT)
        mapped = INTENT_TO_AGENT.get(intent)
        if mapped:
            return [mapped] if mapped in self.agents else []
        # Direct key match
        if intent in self.agents:
            return [intent]
        # C-1: match on _-delimited boundaries only ("run_ar_checker" →
        # "ar_checker", but "approve_thing" must never match "ar_checker").
        norm = intent.lower()
        for key in self.agents:
            k = key.lower()
            if (norm.endswith("_" + k) or norm.startswith(k + "_")
                    or f"_{k}_" in norm):
                return [key]
        # Fall back to keyword routing on the intent string itself
        return self._keyword_route(intent)["agents"]

    # ── Monthly workflow ───────────────────────────────────────────────────────

    def get_monthly_workflow(self) -> list[dict]:
        """
        Return canonical monthly workflow in execution order.
        This is the full end-of-month sequence run each month.
        """
        return [
            {"step": 1, "agent": "ppa_invoicing",
             "description": "Run PPA invoicing pipeline (2nd of month)",
             "when": "2nd"},
            {"step": 2, "agent": "bank_downloader",
             "description": "Download all bank statements (3rd of month)",
             "when": "3rd"},
            {"step": 3, "agent": "ar_checker",
             "description": "Reconcile AR against QBO deposits (5th of month)",
             "when": "5th"},
            {"step": 4, "agent": "cash_management",
             "description": "Run cash analysis for upcoming lease payments (25th of month)",
             "when": "25th"},
        ]