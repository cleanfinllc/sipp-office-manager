"""
LLM Client - Gemini API interface for language model inference.

All callers (router, supervisor, data_analyst, llm-helper) use this module.
Configure the model in config/llm.json. Requires GEMINI_API_KEY env var.
"""

from __future__ import annotations

import dataclasses
import json
import structlog
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from core.prompts import plain, render

logger = structlog.get_logger(__name__)

@dataclass
class LLMConfig:
    """Configuration for LLM client. Loaded from config/llm.json."""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""          # overridden by GEMINI_API_KEY env var
    gemini_timeout: int = 60

    # A3 — task-specific model overrides. "" = use gemini_model. These are the
    # SINGLE source for task→model mapping (generate_sql uses sql_model, chat
    # uses summary_model); no task hardcodes a model string anywhere else.
    sql_model: str = ""                # text-to-SQL generation
    summary_model: str = ""            # answer synthesis / free-form chat

    # Per-task model + thinking level. THE single source for "which model, how
    # hard does it think" — see task_settings(). Shape:
    #   {"default": {"thinking_level": "minimal"},
    #    "review":  {"model": "gemini-3.8-flash", "thinking_level": "low"}, ...}
    # A task without "model" inherits gemini_model; without "thinking_level"
    # inherits the "default" task's. Empty = the pre-task behaviour exactly.
    tasks: Dict[str, Dict[str, str]] = dataclasses.field(default_factory=dict)

    cache_site_resolutions: bool = True
    max_tokens_extraction: int = 1024
    max_tokens_routing: int = 512

    # LiteLLM abstraction fields (empty = use Gemini via _GeminiBackend)
    llm_provider: str = ""
    llm_model: str = ""
    embed_model: str = ""
    embed_dimensions: int = 0

    def task_settings(self, task: str) -> tuple:
        """(model, thinking_level) for a named task — the one lookup everything uses.

        Precedence for the model: tasks[task].model, then the legacy per-task
        field (sql_model / summary_model), then the "default" task's model, then
        gemini_model. The thinking level is tasks[task].thinking_level, else the
        "default" task's. Callers never read a model string out of the config
        themselves.
        """
        cfg = self
        tasks = cfg.tasks or {}
        spec = tasks.get(task) or {}
        dflt = tasks.get("default") or {}
        legacy = {"sql": cfg.sql_model, "summary": cfg.summary_model}.get(task, "")
        model = (spec.get("model") or legacy or dflt.get("model")
                 or cfg.gemini_model)
        level = spec["thinking_level"] if "thinking_level" in spec \
            else dflt.get("thinking_level", "")
        return model, (level or "")

    @classmethod
    def from_config(cls, config_file: str = None) -> "LLMConfig":
        """Load config from JSON; unknown keys are silently ignored.

        Defaults to the local-first config/llm.json (config/local/ wins), which
        also makes the lookup independent of the current working directory.
        """
        if config_file is None:
            from core.config_loader import config_path
            config_file = str(config_path("llm.json"))
        if os.path.exists(config_file):
            with open(config_file, encoding="utf-8") as f:
                data = json.load(f)
            known = {f.name for f in dataclasses.fields(cls)}
            return cls(**{k: v for k, v in data.items() if k in known})
        return cls()


# ── Thinking levels ────────────────────────────────────────────────────────────
# Gemini 3.x models take a thinking_level and THINK BY DEFAULT; thinking tokens
# are billed as output. Which levels a model accepts differs (3.8 Flash rejects
# "minimal" with a 400), so the table is explicit and unknown models get no
# thinking config rather than a guess that could 400 a production call.
# Source: Google's "Gemini thinking" page, checked 2026-11-02.
_THINKING_LEVELS: Dict[str, frozenset] = {
    "gemini-3.8-flash": frozenset({"low", "medium", "high"}),
    "gemini-3.6-flash": frozenset({"minimal", "low", "medium", "high"}),
    "gemini-3.5-flash-lite": frozenset({"minimal", "low", "medium", "high"}),
    "gemini-3.1-pro-preview": frozenset({"low", "medium", "high"}),
}


def resolve_thinking_level(model: str, level: str) -> Optional[str]:
    """The thinking_level to SEND for (model, requested level), or None to send none.

    - "" or a model that is not a known 3.x Gemini: nothing is sent (2.x models
      use a different knob and unknown 3.x models might reject the value).
    - "minimal" on a model that lacks it is raised to "low" — the closest level
      it accepts — instead of failing the call.
    - Any other level the model does not accept is dropped with a warning.
    """
    level = (level or "").strip().lower()
    allowed = _THINKING_LEVELS.get((model or "").strip())
    if not level or allowed is None:
        return None
    if level in allowed:
        return level
    if level == "minimal" and "low" in allowed:
        return "low"
    logger.warning("thinking_level %r is not supported by %s (allowed: %s) — "
                   "sending none", level, model, sorted(allowed))
    return None


class _GeminiBackend:
    """Google Gemini API backend (google-genai SDK).

    Every request goes through _generate_content(), which is the ONE place the
    thinking config is attached, usage is logged and no sampling parameter is
    set. temperature/top_p/top_k are deliberately never sent: Google documents
    them as ignored or discouraged on the Gemini 3.x models, so determinism
    comes from response schemas and a pinned thinking_level instead.
    """

    def __init__(self, model: str, api_key: str, thinking_level: str = "",
                 task: str = ""):
        try:
            from google import genai
            from google.genai import types as _gtypes
        except ImportError:
            raise RuntimeError(
                "google-genai not installed. Run: pip install google-genai"
            )
        key = os.environ.get("GEMINI_API_KEY") or api_key
        if not key:
            raise RuntimeError(
                "Gemini API key not set. "
                "Set the GEMINI_API_KEY environment variable or add "
                "gemini_api_key to config/llm.json."
            )
        self._client = genai.Client(api_key=key)
        self._types = _gtypes
        self.model = model
        self.thinking_level = thinking_level
        self.task = task
        self.last_usage: Dict[str, Any] = {}

    # ── the single request path ────────────────────────────────────────────────

    def _cfg(self, **kw):
        level = resolve_thinking_level(self.model, self.thinking_level)
        if level:
            kw["thinking_config"] = self._types.ThinkingConfig(thinking_level=level)
        return self._types.GenerateContentConfig(**kw)

    def _generate_content(self, contents, **cfg_kw):
        # The SDK gets EXACT str objects: a RenderedPrompt system instruction
        # was silently dropped and a RenderedPrompt user turn answered "400
        # Request has empty input" (live, 2026-11-13). The originals are kept
        # for the trace.
        system = cfg_kw.get("system_instruction")
        if system is not None:
            cfg_kw["system_instruction"] = plain(system)
        resp = self._client.models.generate_content(
            model=self.model, config=self._cfg(**cfg_kw), contents=plain(contents))
        self._note_usage(resp, system, contents)
        return resp

    def _note_usage(self, resp, system=None, contents=None) -> None:
        """Log token usage per call so spend can be attributed to a task.

        Thinking tokens are billed as output and are NOT in the visible answer,
        so without this line a model that thinks too much is invisible. Never
        raises: usage is telemetry, not part of the answer.
        """
        try:
            u = resp.usage_metadata
            self.last_usage = {
                "task": self.task or "default",
                "model": self.model,
                "thinking_level": resolve_thinking_level(self.model, self.thinking_level) or "",
                "prompt_tokens": getattr(u, "prompt_token_count", 0) or 0,
                "output_tokens": getattr(u, "candidates_token_count", 0) or 0,
                "thought_tokens": getattr(u, "thoughts_token_count", 0) or 0,
            }
            # Which reviewed prompt (config/prompts/<id>.md) and which exact
            # rendering produced this call — core/prompts.RenderedPrompt.
            from core.prompts import trace_fields
            self.last_usage.update(trace_fields(system, contents))
            logger.info("llm_usage", **self.last_usage)
        except Exception:
            pass

    def _json(self, contents, **cfg_kw):
        """generate_content + json.loads, re-asking ONCE on malformed JSON.

        Measured 2026-11-02: gemini-3.5-flash-lite at thinking_level=low
        returned unparseable JSON on 1 of 10 routing prompts. One retry is
        cheaper than a failed agent step; a second failure still raises.
        """
        for attempt in (1, 2):
            resp = self._generate_content(contents, **cfg_kw)
            try:
                return json.loads(resp.text)
            except (json.JSONDecodeError, TypeError) as exc:
                if attempt == 2:
                    raise
                logger.warning("llm_json_retry", task=self.task or "default",
                               model=self.model, error=str(exc)[:120])

    # ── public calls ───────────────────────────────────────────────────────────

    def generate_text(self, system: str, user: str) -> str:
        resp = self._generate_content(user, system_instruction=system)
        return resp.text.strip()

    def _generate(self, system: str, user: str) -> dict:
        # Every caller of this path is making a DECISION — AP document
        # classification, intent routing, SQL generation, supervisor review —
        # not writing prose. The 2.5-era fix was temperature=0.0 (the same AP
        # invoice had classified "invoice" at 05:08 and "other" at 05:11 and our
        # own AR invoices were booked as bills we owe). On 3.x temperature is
        # ignored, so repeatability now rests on the JSON mime type and a
        # pinned, low thinking_level per task (config/llm.json "tasks").
        return self._json(user, system_instruction=system,
                          response_mime_type="application/json")

    def generate_structured(self, system: str, user: str, response_schema) -> dict:
        """Generate JSON constrained by a response_schema (Enum or dict schema).
        Uses Gemini native structured output."""
        return self._json(user, system_instruction=system,
                          response_mime_type="application/json",
                          response_schema=response_schema)

    @property
    def is_gemini(self) -> bool:
        return True

    def generate_json_with_documents(self, system: str, user: str,
                                     documents: list) -> dict:
        """Generate JSON from a prompt plus whole DOCUMENTS (e.g. PDFs).

        Gemini reads a PDF natively — OCR, layout, tables and page structure in
        one pass — so a scanned execution and a born-digital one go through the
        same path. That is materially better than rasterising to PNG or pulling
        text with pdfplumber, both of which lose the table and clause structure
        that coverage-ratio covenants are usually stated in.

        documents: list of (bytes, mime_type). Files at or above ~18MB go via the
        Files API instead of inline bytes, which is the documented inline limit —
        executed loan documents scanned at high DPI routinely exceed it.
        """
        import io
        types = self._types

        INLINE_LIMIT = 18 * 1024 * 1024
        parts, uploaded = [], []
        try:
            for data, mime in documents:
                if len(data) < INLINE_LIMIT:
                    parts.append(types.Part.from_bytes(data=data, mime_type=mime))
                else:
                    f = self._client.files.upload(
                        file=io.BytesIO(data),
                        config=types.UploadFileConfig(mime_type=mime))
                    uploaded.append(f)
                    parts.append(f)
            parts.append(types.Part.from_text(text=user))
            return self._json([types.Content(role="user", parts=parts)],
                              system_instruction=system,
                              response_mime_type="application/json")
        finally:
            for f in uploaded:
                try:
                    self._client.files.delete(name=f.name)
                except Exception:
                    pass

    def generate_json_with_images(self, system: str, user: str,
                                  image_b64_list: list) -> dict:
        """Generate JSON from a prompt that includes inline PNG images (base64)."""
        import base64
        types = self._types
        parts = [
            types.Part.from_bytes(data=base64.b64decode(b64), mime_type="image/png")
            for b64 in image_b64_list
        ]
        parts.append(types.Part.from_text(text=user))
        return self._json([types.Content(role="user", parts=parts)],
                          system_instruction=system,
                          response_mime_type="application/json")

    def is_available(self) -> bool:
        return True

class _LiteLLMBackend:
    """LiteLLM backend — supports OpenAI, Anthropic, Bedrock, Azure, Gemini."""

    def __init__(self, model: str):
        try:
            import litellm  # noqa: F401
        except ImportError:
            raise RuntimeError(
                "litellm not installed. Run: pip install litellm"
            )
        self.model = model

    def generate_text(self, system: str, user: str) -> str:
        import litellm
        resp = litellm.completion(
            model=self.model,
            messages=plain([
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ]),
        )
        return resp.choices[0].message.content.strip()

    def _generate(self, system: str, user: str) -> dict:
        import litellm
        resp = litellm.completion(
            model=self.model,
            messages=plain([
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ]),
            response_format={"type": "json_object"},
            temperature=0.0,   # decisions, not prose — see the Gemini backend
        )
        return json.loads(resp.choices[0].message.content)

    def generate_json_with_images(self, system: str, user: str,
                                  image_b64_list: list) -> dict:
        """Vision call using OpenAI-compatible image_url format (works for most providers)."""
        import litellm
        content = [
            {"type": "image_url",
             "image_url": {"url": f"data:image/png;base64,{b64}"}}
            for b64 in image_b64_list
        ]
        content.append({"type": "text", "text": user})
        resp = litellm.completion(
            model=self.model,
            messages=plain([
                {"role": "system", "content": system},
                {"role": "user",   "content": content},
            ]),
            response_format={"type": "json_object"},
        )
        return json.loads(resp.choices[0].message.content)

    def is_available(self) -> bool:
        return True

class LLMClient:
    """
    Gemini-backed LLM client.

    All public methods share the same interface so callers are
    independent of the underlying model configuration.
    """

    def __init__(self, config: Optional[LLMConfig] = None):
        self.config = config or LLMConfig.from_config()
        self._resolution_cache: Dict[str, str] = {}
        self._inverter_match_cache: Dict[tuple, Optional[int]] = {}
        # Audit capture for the last classify_intent()/review_output() call —
        # populated so callers (Router, Supervisor) can persist the exact
        # prompt/response behind a routing or risk decision. See core/llm_audit.py.
        self._last_intent_audit: Optional[Dict[str, Any]] = None
        self._last_review_audit: Optional[Dict[str, Any]] = None
        use_litellm = (
            self.config.llm_provider and
            self.config.llm_provider.lower() not in ("gemini", "google")
        ) or (
            "/" in (self.config.llm_model or "")
            and not (self.config.llm_model or "").startswith("gemini/")
        )
        self._task_backends: Dict[str, Any] = {}
        if use_litellm:
            model = self.config.llm_model or self.config.llm_provider
            self._backend = _LiteLLMBackend(model=model)
            logger.info("LLMClient: LiteLLM (%s)", model)
        else:
            model, level = self.task_settings("default")
            self._backend = self._make_backend(model, thinking_level=level, task="default")
            logger.info("LLMClient: Gemini (%s, thinking=%s)", model, level or "-")

    # ── Availability ───────────────────────────────────────────────────────────

    def is_available(self) -> bool:
        return self._backend.is_available()

    # ── Provider-agnostic backend factory ──────────────────────────────────────

    def task_settings(self, task: str) -> tuple:
        """(model, thinking_level) for a named task. See LLMConfig.task_settings."""
        return self.config.task_settings(task)

    def _backend_for(self, task: str):
        """The (cached) backend configured for a task."""
        if not task or task == "default":
            return self._backend
        be = self._task_backends.get(task)
        if be is None:
            model, level = self.task_settings(task)
            be = self._make_backend(model, thinking_level=level, task=task)
            self._task_backends[task] = be
        return be

    def _make_backend(self, model: str, thinking_level: str = "", task: str = ""):
        """Create the correct backend for a given model name.
        Routes to LiteLLM for non-Gemini providers configured via llm_provider
        (e.g. openai/*, bedrock/*); GeminiBackend for gemini-* models."""
        cfg = self.config
        use_litellm = (cfg.llm_provider and cfg.llm_provider.lower() not in ("gemini", "google")) or \
                      ("/" in (model or "") and not (model or "").startswith("gemini"))
        if use_litellm:
            return _LiteLLMBackend(model=model)
        return _GeminiBackend(model=model, api_key=cfg.gemini_api_key,
                              thinking_level=thinking_level, task=task)

    def _resolve_backend(self, model_override: str | None = None, task: str | None = None):
        """Backend for a call: an explicit model wins (keeping the task's thinking
        level), else the task's backend, else the default."""
        if model_override:
            level = self.task_settings(task or "default")[1]
            return self._make_backend(model_override, thinking_level=level, task=task or "")
        return self._backend_for(task) if task else self._backend

    # ── Internal dispatch ──────────────────────────────────────────────────────

    def _call_text(self, system: str, user: str, model_override: str | None = None,
                   task: str | None = None) -> str:
        if model_override or task:
            try:
                return self._resolve_backend(model_override, task).generate_text(
                    system=system, user=user)
            except Exception:
                logger.warning("task %r / model_override %r failed, falling back to default",
                               task, model_override)
        return self._backend.generate_text(system=system, user=user)

    def _call_json(self, system: str, user: str, task: str | None = None) -> Dict[str, Any]:
        return self._resolve_backend(None, task)._generate(system=system, user=user)

    # Valid intent categories for structured output
    _INTENT_CATEGORIES = [
        "run_ar_checker", "run_ap_checker", "run_om_manager", "run_invoicing",
        "run_cash_management", "run_bank_downloader", "run_file_renamer",
        "analyze_financials", "analyze_om", "ae_live", "warehouse", "confirmation",
        # Handled by core/orchestrator (see core.orchestrator.service.ORCHESTRATOR_INTENTS).
        "lookup_invoice", "site_performance", "ticket_status", "orchestrate",
    ]

    def _call_structured(self, system: str, user: str, model_override: str | None = None,
                         task: str | None = None) -> str:
        """Structured intent classification — uses Gemini native response_schema (Enum)
        or LiteLLM json_object mode. Returns the intent string directly."""
        backend = self._resolve_backend(model_override, task)
        if getattr(backend, 'is_gemini', False):
            from enum import Enum
            class IntentEnum(Enum):
                run_ar_checker = "run_ar_checker"
                run_ap_checker = "run_ap_checker"
                run_om_manager = "run_om_manager"
                run_invoicing = "run_invoicing"
                run_cash_management = "run_cash_management"
                run_bank_downloader = "run_bank_downloader"
                run_file_renamer = "run_file_renamer"
                analyze_financials = "analyze_financials"
                analyze_om = "analyze_om"
                ae_live = "ae_live"
                warehouse = "warehouse"
                confirmation = "confirmation"
                lookup_invoice = "lookup_invoice"
                site_performance = "site_performance"
                ticket_status = "ticket_status"
                orchestrate = "orchestrate"
            result = backend.generate_structured(system=system, user=user, response_schema=IntentEnum)
            # Enum schema returns the string value directly
            if isinstance(result, str) and result in self._INTENT_CATEGORIES:
                return result
            # Fallback: if result is a dict with an intent key
            if isinstance(result, dict) and result.get("intent") in self._INTENT_CATEGORIES:
                return result["intent"]
            logger.warning("Structured output returned unexpected format: %s", result)
            raise ValueError(f"Unexpected structured output: {result}")
        else:
            # LiteLLM: use json_object mode with enum instruction in system prompt
            intent_list = ", ".join(self._INTENT_CATEGORIES)
            enum_instruction = render("router_enum_instruction", intent_list=intent_list)
            import litellm
            resp = litellm.completion(
                model=backend.model,
                messages=plain([
                    {"role": "system", "content": system + enum_instruction},
                    {"role": "user", "content": user},
                ]),
                response_format={"type": "json_object"},
            )
            result = json.loads(resp.choices[0].message.content)
            if isinstance(result, dict) and result.get("intent") in self._INTENT_CATEGORIES:
                return result["intent"]
            if isinstance(result, str) and result in self._INTENT_CATEGORIES:
                return result
            logger.warning("LiteLLM structured output unexpected format: %s", result)
            raise ValueError(f"Unexpected LiteLLM structured output: {result}")

    def _explain_intent(self, text_to_classify: str, intent: str,
                         model_override: str | None = None,
                         task: str | None = None) -> str:
        """Best-effort one-sentence rationale for an ALREADY-DECIDED intent —
        purely for audit (routing_log.reasoning / llm_audit_log), never fed
        back into the routing decision.

        This is a SEPARATE call, not a field added to the classification
        schema — adding a "reasoning" field to _call_structured's response
        schema measurably shifted real classifications on borderline requests
        (verified against the live Gemini API: "What are the O&M costs for
        Q1?" classified analyze_financials with the bare-enum schema,
        analyze_om with a reasoning field added, even with the reasoning
        field generated first). Explaining a decision that has already been
        made carries none of that risk. Never raises — a failed explanation
        just leaves reasoning empty, exactly like before this feature existed."""
        try:
            backend = self._resolve_backend(model_override, task)
            system = render("router_explain_intent", intent=intent)
            return backend.generate_text(system=system, user=text_to_classify).strip()
        except Exception as exc:
            logger.debug("classify_intent: reasoning explain call failed (%s)", exc)
            return ""

    # ── Public API ─────────────────────────────────────────────────────────────

    def _orchestrator_model(self) -> str | None:
        """Model name used for intent routing (the "routing" task), or None when
        it is the default model."""
        model, _ = self.task_settings("routing")
        return None if model == self.task_settings("default")[0] else model

    def classify_intent(self, prompt: str, history: list | None = None) -> str:
        """
        Classify a natural-language request into an intent string.
        Returns e.g. "run_ar_checker", "analyze_financials".
        """
        # Confirmation re-targeting (Fix 1B(c)):
        # When the user sends a confirmation ("ok", "yes", etc.) that follows a
        # prior substantive user turn, classify THAT prior message so the task
        # CONTINUES. Only cold confirmations (no prior turn) return "confirmation".
        from core.router import is_confirmation_message
        _is_conf = is_confirmation_message(prompt)
        _text_to_classify = prompt

        if _is_conf and history:
            # Walk backwards through history to find the last substantive user turn
            for turn in reversed(history):
                if turn.get("role") == "user":
                    prior_msg = str(turn.get("content", "")).strip()
                    if prior_msg and not is_confirmation_message(prior_msg):
                        _text_to_classify = prior_msg
                        break
            # If no prior substantive turn found, this is a cold confirmation
            if _text_to_classify == prompt:
                # No LLM call made — reset so a stale audit from a PRIOR
                # classify_intent() call doesn't get attributed to this one.
                self._last_intent_audit = None
                return "confirmation"
        elif _is_conf:
            # Cold confirmation — no history at all
            self._last_intent_audit = None
            return "confirmation"

        # The categories and rules are config/prompts/router_classify_intent.md;
        # the RAG examples below are its only variable part.
        examples_block = ""

        # RAG: inject past routing examples to improve classification accuracy
        # Skip for confirmations and very short messages to avoid poisoning
        if not _is_conf and len(_text_to_classify.split()) >= 4:
            try:
                from core.rag_retriever import retrieve_routing_examples
                examples = retrieve_routing_examples(_text_to_classify, k=3)
                if examples:
                    ex_block = "\n".join(
                        f"  User: {r['metadata'].get('request', '')}\n  Intent: {r['metadata'].get('intent', '')}"
                        for r in examples
                    )
                    examples_block = ex_block
                    logger.debug("RAG: injected %d routing examples", len(examples))
            except Exception:
                pass  # graceful degradation

        system = render("router_classify_intent", examples=examples_block,
                        text_fallback=False)

        # Build user text with conversation history context when available
        history_text = ""
        if history:
            recent = history[-6:]  # last 3 pairs
            history_lines = []
            for turn in recent:
                role = turn.get("role", "user")
                content = str(turn.get("content", ""))[:400]
                history_lines.append(f"  {role}: {content}")
            history_text = "\n".join(history_lines)
        user_text = render("router_classify_intent_user", history=history_text,
                           message=_text_to_classify)

        model = None  # model is chosen by the "routing" task, never overridden here
        audit_prompt = f"[SYSTEM]\n{system}\n\n[USER]\n{user_text}"
        audit_model = getattr(self._backend_for("routing"), "model", "")

        # Try structured output first (Enum-constrained, more reliable) — the
        # DECISION call itself is byte-for-byte the original _call_structured;
        # reasoning is captured by a separate, decision-blind call below so it
        # can never influence which intent gets picked (see _explain_intent).
        t0 = time.perf_counter()
        try:
            result = self._call_structured(system=system, user=user_text, task="routing")
            latency_ms = int((time.perf_counter() - t0) * 1000)
            if result in self._INTENT_CATEGORIES:
                logger.debug("classify_intent: structured=%s (model=%s)", result, model)
                reasoning = self._explain_intent(_text_to_classify, result, task="routing")
                self._last_intent_audit = {
                    "model": audit_model,
                    "prompt": audit_prompt,
                    "reasoning": reasoning,
                    "raw_response": result,
                    "latency_ms": latency_ms,
                    "source": "structured",
                    "error": None,
                }
                return result
            logger.warning("classify_intent: structured returned invalid '%s', falling back", result)
        except Exception as exc:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            logger.warning("classify_intent: structured output failed (%s), falling back to text", exc)
            self._last_intent_audit = {
                "model": audit_model,
                "prompt": audit_prompt,
                "reasoning": "",
                "raw_response": None,
                "latency_ms": latency_ms,
                "source": "structured",
                "error": str(exc),
            }

        # Fallback: free-text classification
        t0 = time.perf_counter()
        fallback_system = render("router_classify_intent", examples=examples_block,
                                 text_fallback=True)
        result = self._call_text(system=fallback_system, user=user_text, task="routing").strip()
        latency_ms = int((time.perf_counter() - t0) * 1000)
        logger.debug("classify_intent: text_fallback=%s (model=%s)", result, model)
        reasoning = self._explain_intent(_text_to_classify, result, task="routing") if result else ""
        self._last_intent_audit = {
            "model": audit_model,
            "prompt": audit_prompt,
            "reasoning": reasoning,
            "raw_response": result,
            "latency_ms": latency_ms,
            "source": "text_fallback",
            "error": None,
        }
        return result

    def save_routing_example(self, request: str, intent: str) -> None:
        """Save a confirmed routing decision to the RAG vector store (non-blocking)."""
        try:
            from core.vector_store import get_vector_store
            get_vector_store().upsert(
                "routing_example",
                f"User: {request}\nIntent: {intent}",
                {"request": request, "intent": intent},
            )
        except Exception:
            pass  # non-blocking

    def generate_sql(self, question: str, schema: str) -> str:
        """Generate a DuckDB SQL query from a natural-language question."""
        user = render("sql_question", question=question)
        raw = self._call_text(system=schema, user=user, task="sql")
        return self._extract_sql(raw)

    @staticmethod
    def _extract_sql(raw: str) -> str:
        """Strip markdown fences and JSON wrappers from an LLM SQL response."""
        import re
        text = raw.strip()
        # Strip ```sql ... ``` or ```json ... ``` or ``` ... ```
        text = re.sub(r"^```[a-z]*\n?", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\n?```$", "", text)
        text = text.strip()
        # sql_system asks for {"sql": ..., "reasoning": ...} and tells the
        # model to set "sql" to null when no query is needed, so null is a
        # contracted answer, not a malformed one. It used to reach
        # None.strip() and crash the analyst chat (OPEN_WORK §15). Any JSON
        # object without a string "sql" means "no query": return "" and let
        # the caller report that, never the JSON text as if it were SQL.
        if text.startswith("{"):
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                return text
            if isinstance(obj, dict):
                sql = obj.get("sql")
                return sql.strip() if isinstance(sql, str) else ""
        return text

    def review_output(self, agent_output: str) -> Dict[str, Any]:
        """
        Review agent output.
        Returns {"approved": bool, "notes": str}.
        """
        # Reset the audit capture at entry so a stale audit from a PRIOR
        # review_output() call is never persisted under a new run_id if this
        # call throws before the LLM call (Supervisor._save_llm_audit reads
        # _last_review_audit on its failure path).
        self._last_review_audit = None
        system = render("supervisor_review")
        audit_prompt = f"[SYSTEM]\n{system}\n\n[USER]\n{agent_output}"
        audit_model = getattr(self._backend_for("review"), "model", "")
        t0 = time.perf_counter()
        try:
            result = self._call_json(system=system, user=agent_output, task="review")
        except Exception as exc:
            self._last_review_audit = {
                "model": audit_model,
                "prompt": audit_prompt,
                "raw_response": None,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "error": str(exc),
            }
            raise
        latency_ms = int((time.perf_counter() - t0) * 1000)
        self._last_review_audit = {
            "model": audit_model,
            "prompt": audit_prompt,
            "raw_response": json.dumps(result),
            "latency_ms": latency_ms,
            "error": None,
        }
        # A reply with no "approved" key is NOT a verdict and is returned as it
        # came. Synthesising {"approved": False} here stored a clean run as an
        # LLM-sourced failure and made the supervisor's rule-engine fallback
        # unreachable — it keys on the missing verdict.
        return result

    def extract_structured(self, text: str,
                           schema: Dict[str, Any]) -> Dict[str, Any]:
        """Extract structured data from unstructured text according to a schema."""
        schema_str = json.dumps(schema, indent=2)
        system = render("llm_extract_structured", schema_json=schema_str)
        return self._call_json(system=system, user=text)

    def resolve_site_name(self, name: str, candidates: List[str]) -> str:
        """
        Resolve an ambiguous site name to the best match from candidates.
        Uses exact match, then LLM fuzzy match. Results are cached.
        Returns the matched candidate, or the original name if no match.
        """
        if self.config.cache_site_resolutions and name in self._resolution_cache:
            return self._resolution_cache[name]

        # Exact match (case-insensitive)
        name_lower = name.lower().strip()
        for candidate in candidates:
            if candidate.lower().strip() == name_lower:
                if self.config.cache_site_resolutions:
                    self._resolution_cache[name] = candidate
                return candidate

        # LLM fuzzy match
        candidates_str = "\n".join(f"- {c}" for c in candidates)
        system = render("llm_resolve_site_name")
        user = render("llm_resolve_site_name_user", name=name, candidates=candidates_str)
        result = self._call_text(system=system, user=user).strip()

        # Verify result is actually in candidates
        if result not in candidates:
            for candidate in candidates:
                if name_lower in candidate.lower() or candidate.lower() in name_lower:
                    result = candidate
                    break
            else:
                result = name

        if self.config.cache_site_resolutions:
            self._resolution_cache[name] = result
        return result

    def draft_email_opening(self, context: Dict[str, Any]) -> str:
        """Draft a professional opening sentence for an O&M vendor dispatch email."""
        system = render("llm_draft_email_opening")
        return self._call_text(system=system, user=json.dumps(context, indent=2))

    def generate_text(self, system: str, user: str,
                      model_override: str | None = None,
                      task: str | None = None) -> str:
        """Public passthrough to _call_text for the orchestrator and external callers."""
        return self._call_text(system=system, user=user,
                               model_override=model_override, task=task)

    def generate_json(self, system: str, user: str,
                      task: str | None = None) -> Optional[Dict[str, Any]]:
        """Public passthrough to _call_json for the orchestrator and external callers."""
        return self._call_json(system=system, user=user, task=task)

    def call_with_images(self, system: str, user: str,
                         image_b64_list: list,
                         task: str | None = None) -> Optional[Dict[str, Any]]:
        """Call Gemini with inline PNG images (base64) for scanned PDF extraction."""
        try:
            return self._resolve_backend(None, task).generate_json_with_images(
                system, user, image_b64_list)
        except Exception as exc:
            logger.warning("LLMClient vision call failed: %s", exc)
            return None

    def call_with_documents(self, system: str, user: str,
                            documents: list,
                            task: str | None = None) -> Optional[Dict[str, Any]]:
        """Call Gemini with whole documents (PDFs). documents: [(bytes, mime)]."""
        fn = getattr(self._resolve_backend(None, task), "generate_json_with_documents", None)
        if fn is None:
            logger.warning("Backend %s has no native document support",
                           type(self._backend).__name__)
            return None
        try:
            return fn(system, user, documents)
        except Exception as exc:
            logger.warning("LLMClient document call failed: %s", exc)
            return None

    def match_open_incident(self, incoming_name: str, site_name: str,
                            candidates: List[Dict]) -> Optional[int]:
        """LLM semantic match: does incoming_name refer to the same physical inverter
        as any open incident in candidates?

        candidates: list of dicts with incident_id, ae_inverter_name, fault_type, status.
        Returns matched incident_id or None. Cached by (site_name, normalized_name).
        """
        cache_key = (site_name, " ".join(incoming_name.lower().split()))
        if cache_key in self._inverter_match_cache:
            return self._inverter_match_cache[cache_key]

        if not candidates:
            self._inverter_match_cache[cache_key] = None
            return None

        candidate_lines = "\n".join(
            f"- incident_id={c['incident_id']}: inverter \"{c['ae_inverter_name']}\", "
            f"fault={c.get('fault_type', '?')}, status={c.get('status', '?')}"
            for c in candidates
        )
        system = render("llm_match_open_incident")
        user = render("llm_match_open_incident_user", site_name=site_name,
                      incoming_name=incoming_name, candidates=candidate_lines)
        result = self._call_json(system=system, user=user)
        matched_id = None
        if result and result.get("confidence") in ("high", "medium"):
            raw_id = result.get("matched_incident_id")
            if isinstance(raw_id, int):
                matched_id = raw_id

        self._inverter_match_cache[cache_key] = matched_id
        return matched_id

    def chat(self, message: str) -> str:
        """Free-form chat. Used by the dashboard Q&A and cmd_ask.

        Also the answer-synthesis backend (data_analyst._synthesize), so the
        summary_model override applies here (A3); "" = gemini_model default.
        """
        system = render("llm_chat")
        return self._call_text(system=system, user=message, task="summary")
