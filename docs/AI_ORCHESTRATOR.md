# AI_ORCHESTRATOR.md — LLM Orchestration & Usage Rules

> **Audience:** AI coding agents working on this repo.
> **Sanitization:** no real tenant identity here — company/entity names, emails
> and project ids live in `config/local/` (gitignored). Placeholders and config
> pointers only.

## What this is

One LLM client (`core/llm_client.py`) backs three orchestrator modes plus a set
of extraction/classification call sites, under a strict doctrine: **an LLM may
classify a name or author a proposal for a human to approve; code does the
arithmetic and code applies the writes.**

```
user request ──► classify_intent (core/llm_client.py:420, Enum-constrained)
                     │
     ┌───────────────┼──────────────────────┐
     ▼               ▼                      ▼
 run_* intent    analyze_* /            ae_live
     │           data_question              │
     ▼               ▼                      ▼
 ACTION MODE     ANALYST MODE          AE LIVE MODE
 Router →        DataAnalyst           AEAnalyst (LangGraph ReAct)
 agent subprocess  │                      │
     │           LLM writes DuckDB SQL  Gemini tool-loop over:
     ▼             │                    · PowerTrack MCP tools
 Supervisor      DuckDB executes        · sipp_db MCP (stdio)
 LLM review        (in-memory, fed      · local tools:
 (stdout only)      from Postgres)        query_om_incident_tracker
     │             │                      query_ae_production
     ▼           LLM synthesizes          query_inverter_fleet_status
 runs row        plain-English answer       │
                                            ▼
                                      answer + tool_trace
                                      (logged via core/ae_query_log)
```

## The three modes

| Mode | Entry | Flow | Anchors |
|---|---|---|---|
| **Action** | `office_manager.py run "<nl request>"` | intent → agent(s) → run → Supervisor review → executive summary | `office_manager.py:94`, `core/router.py:100`, `core/supervisor.py:36` |
| **Analyst** | `office_manager.py analyze "<question>"` | LLM generates DuckDB SQL → executes across all five agent DBs loaded into in-memory DuckDB → LLM synthesizes answer | `core/data_analyst.py:671` (`answer`), `:474` (`_get_conn`), `:399` (`SQL_SYSTEM_PROMPT`) |
| **AE Live** | `office_manager.py ae "<question>"` | LangGraph `create_react_agent` (Gemini) + PowerTrack MCP tools + local DB tools; every tool call traced and logged | `core/ae_analyst.py:723` (`AEAnalyst`), `:782` (`_build_agent`), `:148` (local tools) |

Intent routing decides among them: `analyze_*`/`data_question` and `ae_live`
map to **no agent** (`core/router.py:276`) and `cmd_run` hands off to
`cmd_analyze`/`cmd_ae` (`office_manager.py:161-177`).

## Provider abstraction — swapping models

`LLMClient` (`core/llm_client.py:251`) picks a backend from
`config/llm.json` (template tracked; real values in `config/local/llm.json`):

| Config | Backend | Rule |
|---|---|---|
| default (`llm_provider` empty) | `_GeminiBackend` (`llm_client.py:54`, google-genai SDK) | model = `gemini_model` (default `gemini-2.5-flash`); key from `GEMINI_API_KEY` env or `gemini_api_key` |
| `llm_provider` not gemini/google, **or** `llm_model` contains `/` and isn't `gemini/*` | `_LiteLLMBackend` (`llm_client.py:192`) | any LiteLLM provider: `openai/gpt-4o`, `bedrock/...`, etc. Selection logic at `llm_client.py:268` |

Per-role model keys in `llm.json`:

| Key | Used for |
|---|---|
| `gemini_model` | default backend + extraction pass (terms ingestion, covenants, AP parse) |
| `orchestrator_model` | intent routing override (`llm_client.py:407`) |
| `ae_chat_model` | AE Live ReAct agent (`ae_analyst.py:730`) **and** the terms-ingestion reconcile pass (`agents/terms_ingestion.py:434`) |
| `mcp_servers.powertrack` / `.sipp_db` | MCP endpoints for AE Live (URL/env override, bearer token via `core/mcp_token_manager`, or OAuth) |

**Decisions run at temperature 0.** Every JSON/structured call pins
`temperature=0.0` (`llm_client.py:84-100`): left at the sampling default, the
same AP invoice classified differently minutes apart. Prose paths
(`generate_text`) are the only unpinned ones.

## Intent routing details (core/router.py + llm_client.py)

- `classify_intent` (`llm_client.py:420`) uses Gemini **Enum-constrained
  structured output** over `_INTENT_CATEGORIES` (`llm_client.py:319`), with a
  free-text fallback. Confirmations ("ok", "yes") re-target the last substantive
  user turn; cold confirmations return `"confirmation"` with **no** LLM call.
- The one-sentence `reasoning` is produced by a **separate, decision-blind
  call** (`_explain_intent`, `llm_client.py:378`) — adding a reasoning field to
  the classification schema measurably shifted borderline classifications, so
  never merge them.
- Every LLM routing decision is persisted: `routing_log` + the exact
  prompt/response in `llm_audit_log` (`db/schema_postgres.sql:587, :598`).
  Supervisor reviews are audited the same way (`supervisor.py:248`).
- **Keyword fallback is deliberately timid** (`router.py:203`): with the LLM
  down, a non-imperative request (`_is_imperative`, `router.py:191-201`) never
  runs an agent — it asks for clarification. Data-question words were removed
  from `om_manager`'s keywords after "list the LLCs" triggered real pipeline
  runs. RAG examples of past routings are injected but confirmations/short
  messages are never saved (`router.py:20-41`).

## Where LLMs are ALLOWED vs FORBIDDEN

The doctrine, instance by instance:

| Area | LLM does | Code/human does | Anchor |
|---|---|---|---|
| **Reserves** | nothing at run time | `config/reserves.json` declares requirement/deductions/allocation; `core/finance/reserves.py` evaluates. Lender covenant numbers must be reproducible — "deliberately not an LLM prompt" | CLAUDE.md §Reserves |
| **Covenant extraction** | proposes: type, threshold, operator, freq, **verbatim quote + page** | writes **nothing** — human copies accepted covenants into `config/local/debt.json`/`leases.json`, then `scripts/sync_finance_terms.py` loads them | `scripts/extract_covenants.py`; `tests/unit/test_covenant_extractor.py` fails the build if the script grows an INSERT or DB connection |
| **QBO class mapping** | classifies an unrecognized QuickBooks Class once (match/create/allocate); verdict recorded in `qbo_class_aliases` | allocation arithmetic (kW-share splits, `qbo_txn_id` preservation, dedup) is code | `modules/om-manager/.../fetch-qbo-costs.py` |
| **Asset terms ingestion** | pass 1 extract (flash) + pass 2 reconcile (pro) → **proposals only**, all `status='pending'` | `apply_proposals` runs only on human-**approved** rows and is pure code (upserts + schedule regeneration); `qa_check` verifies against owner tables | `agents/terms_ingestion.py:626` (propose), `:728` (apply), `:1151` (qa) |
| **AP intake** | classifies the document by the **biller printed on it** (letterhead/"Remit to"), never the email sender | filing, labeling, status transitions are code | `modules/ap-checker/.../step1_fetch.py`; CLAUDE.md §AP Intake |
| **Incident matching** | `match_open_incident` semantic-matches inverter names, gated on high/medium confidence | ticket lifecycle writes are code | `llm_client.py:728` |
| **Ticket identity** | nothing | `scripts/report_ticket_identity.py` reports FK/name contradictions, **exact** normalized-name matches only (fuzzy matching was the defect), writes nothing | `tests/unit/test_ticket_identity_report.py` |
| **Supervisor** | grades a finished run from its output | approval/blocking logic (`_determine_approval`, `can_proceed`) is code | `core/supervisor.py:132, :142` |

Common thread: **a proposal marked applied is not proof a value landed.** Every
apply helper must write the proposal's own value or raise; `qa_check` counts
rows in the **owner tables** (`OWNER_TABLE` → `TARGET_DB`), never its own
bookkeeping (`terms_ingestion.py:1151`).

## Supervisor review semantics

The reviewing LLM sees **one text blob** (`supervisor.py:87-91`): agent name,
effective returncode, duration, stdout, stderr, plus a log-checker note. It does
not see the code, the config, or any convention not stated in that blob.
Consequences:

- **Exit-code notes in stdout are load-bearing.** infra_check exits 0 on YELLOW
  by design; a YELLOW run whose output didn't state the convention was graded
  `failure/high` by a model reasoning from the general "non-zero on failure"
  convention. The note is printed in the run's own output precisely so the
  reviewer can quote it back. Don't remove it; don't make YELLOW non-zero.
- The log checker (`core/log_checker.py`) pre-scans for real bugs regardless of
  exit code and can override rc=0 → effective failure (`supervisor.py:66`).
- ANSI is stripped before output reaches the reviewer (`strip_ansi` in
  `_stream_local`) — a colored blob once fed raw escapes to the supervisor.
- Raw prompt/response of every review is persisted to `llm_audit_log`, even on
  a failed LLM call (`supervisor.py:248`, `llm_client.py:606-641`).

## Text-to-SQL guardrails (core/data_analyst.py)

| Guardrail | Detail | Anchor |
|---|---|---|
| Schema is prompt-injected, exhaustively | `SCHEMA_CONTEXT` describes every loaded table/column; `SQL_SYSTEM_PROMPT` adds DuckDB-dialect rules (aliases mandatory, `MAKE_DATE` not `TO_DATE`, `LIMIT 100` unless aggregating) | `data_analyst.py:76, :399` |
| **`entity_type='spv'` rule** | "project company LLCs" MEANS `WHERE entity_type = 'spv'` — not every `site_registry` row is one. Without this, "the project LLCs" returned one row too many and the answering model dropped a real LLC to fit the count. The rule lives in `SCHEMA_CONTEXT` itself | `data_analyst.py:128-136` |
| Execution is sandboxed by construction | Generated SQL runs against an **in-memory DuckDB** loaded from Postgres via `get_connection()` — never against Postgres directly | `data_analyst.py:474` |
| Hard row scoping at load time | `allowed_llcs` filters rows **before** any generated SQL runs (`_filter_scoped_rows`, key precedence project_co → billed_to_llc → invoice_id → site_id → …); no query can read non-entitled rows | `data_analyst.py:436` |
| SQL extraction is defensive | markdown fences / JSON wrappers stripped (`_extract_sql`) | `llm_client.py:587` |
| RAG feedback loop | successful (question, SQL) pairs and routing examples are stored and re-injected as worked examples; failures and confirmations are not | `data_analyst.py:592, :712` |

## AE Live specifics (core/ae_analyst.py)

- Tools = PowerTrack MCP (streamable_http; bearer token auto-refreshed via
  `core/mcp_token_manager`, or OAuth) + optional `sipp_db` stdio MCP + three
  local LangChain tools (`ae_analyst.py:148`). A failing optional server falls
  back to powertrack-only (`:824-832`).
- `ToolNode(..., handle_tool_errors=True)` (`:845`): tool failures return to the
  model as tool messages so one broken endpoint can't kill the conversation.
- Gemini rejects **int enums** in tool schemas — `_strip_int_enums` (`:508`)
  removes them; the MCP server still validates server-side.
- The system prompt is built from `entities.json`/`sites.json` via
  `config_loader` (`:563`) — a direct `config/` read once silently built the
  site map from `CHANGE_ME` placeholders.
- **Restricted sessions** (`allowed_llcs` set): MCP and the raw-SQL server are
  disabled entirely; only row-scoped local tools remain (`:782-799`), and
  `query_ae_production` is withheld because it can reach the whole monitoring
  account (`:500-504`).
- **None means UNKNOWN, never zero**: a missing production reading is `None`,
  averaged over known days only; an inverter with no known days is never flagged
  underperforming (`summarize_ae_production`, `:94-143`).

## Document extraction rules (terms ingestion + covenants)

Shared machinery: `core/gemini_helper.py::call_gemini_with_documents` hands the
PDF to Gemini **whole** (native OCR/layout/tables; files ≥ ~18 MB via the Files
API, `llm_client.py:121-166`), temperature 0.

| Rule | Why | Anchor |
|---|---|---|
| **Chunk at 25 pages** (`CHUNK_PAGES`) | Not an optimisation — correctness. A 76-page scanned lease sent whole came back "no covenant found" having read only 37 pages. A silent partial read looks exactly like "this document imposes no terms" | `terms_ingestion.py:51`, `extract_covenants.py:163, :204` |
| **Partial-read guard** | if `pages_read < pages` and nothing found, the result carries `'none found' is NOT reliable` | `extract_covenants.py:273`, `terms_ingestion.py:587` |
| **Empty ≠ missing** | `[]` means "these pages state nothing" (the common case) and counts as answered; only no-response subtracts from `pages_read`. Scoring `[]` as failure made the guard cry wolf on every ordinary document | `_chunk_answered`, `terms_ingestion.py:444` |
| **Envelope is a convention, not a contract** | the model may answer with a top-level list, `{"fields": [...]}`, `{"fields": {...}}`, or a keyed dict — `_normalise_extracted_fields` accepts all four. Fixtures here must be written from what the model actually returns, never from what the parser wants | `terms_ingestion.py:503` |
| **Page numbers are excerpt-relative** | each chunk is a standalone PDF whose first page is 1; the prompt pins that convention and `_offset_pages` adds the offset deterministically | `terms_ingestion.py:473` |
| **No quote, no field** | every extracted value carries a verbatim quote + page; the quote proves the extraction, the page sends the human to the clause. Never infer market-standard values; "anticipated/estimated" figures are not operative terms | `config/prompts/terms_extract_system.md`; `config/prompts/covenant_extract_system.md` |
| **Trigger ≠ covenant** | a cash-trap trigger diverts cash; a covenant breach is a default — the prompt separates them | `extract_covenants.py:80-84` |

## Terms apply — three databases, one router

`apply_proposals` (`terms_ingestion.py:728`) dispatches each approved proposal
onto the connection owning its target table:

| Route | Database key |
|---|---|
| `contracts` / `contracts.terms` | `office_manager` |
| `om.ppa_rate_schedule` / `om.ppa_production_guarantees` | `om` |
| `finance.*` | `finance` |

- `TARGET_DB` (`:114`) and `OWNER_TABLE` (`:124`) must cover every table in
  `SECTION_MAP` (`:104`) — pinned in both directions by
  `tests/unit/test_terms_ingestion_apply_router.py`. A new field cannot be added
  to `SECTION_MAP` without a `TARGET_DB` entry.
- Savepoint-per-proposal isolation: one failure rolls back only that proposal;
  document status honestly reflects `applied` / `partially_applied` / `failed`
  with the first skip reason.
- Natural-key descriptors (`project_co+lender`) are resolved to real values at
  propose time (`_resolve_target_key`, `:674`); an unresolvable lender **skips
  with a reason** rather than fabricating a row (`_apply_debt`, `:1007`).
- **`sale_leasebacks` has two writers**: `scripts/sync_finance_terms.py`
  rebuilds each lease with DELETE+INSERT, so it must read and carry
  `security_deposit` and `site_label` (written only by `_apply_slb`) across the
  rebuild. Any new Asset-Terms-owned column on that table joins the carry list.

## Invariants

| Invariant | Anchor |
|---|---|
| Covenant extractor never writes (no INSERT, no DB connection) | `tests/unit/test_covenant_extractor.py` |
| Terms proposals apply only after human approval; qa counts owner tables, not its own bookkeeping | `agents/terms_ingestion.py:728, :1151`; `tests/unit/test_terms_ingestion_apply_router.py` |
| `SECTION_MAP` ⊆ `TARGET_DB` ∧ `OWNER_TABLE` | `tests/unit/test_terms_ingestion_apply_router.py` |
| Decisions at temperature 0 | `core/llm_client.py:84-115, :224` |
| Routing/review prompt+response always audited | `db/schema_postgres.sql:598` (`llm_audit_log`); `core/llm_audit.py` |
| Keyword fallback never runs an agent on a non-imperative request | `core/router.py:244-261`; `tests/test_orchestrator_routing.py` |
| `SIPP_DENY_AGENT_EXEC=1` blocks execution in tests | `office_manager.py:185` |
| Analyst hard-scopes rows at load time when `allowed_llcs` is set | `core/data_analyst.py:436`; unit-tested pure function |
| Restricted AE sessions get no MCP and no raw-SQL tool | `core/ae_analyst.py:782-799` |
| Unknown telemetry is `None`, never 0 | `core/ae_analyst.py:94-143` |
| Config reads go through `config_loader` (direct reads return CHANGE_ME placeholders) | CLAUDE.md §Never open a config path directly |

## Where to change what

| Change | Do this |
|---|---|
| **Swap the LLM provider/model** | Edit `config/local/llm.json`: set `llm_provider` + `llm_model` (LiteLLM route, e.g. `"openai"` + `"openai/gpt-4o"`), or just `gemini_model` for Gemini. No code change; `LLMClient` picks the backend (`llm_client.py:268`) |
| **Change the routing model only** | `orchestrator_model` in llm.json |
| **Change the AE Live / reconcile model** | `ae_chat_model` in llm.json |
| **Add an intent category** | `core/llm_client.py::_INTENT_CATEGORIES` + the `IntentEnum` in `_call_structured` + the system prompt in `classify_intent`, then map it in `core/router.py::_intent_to_agents` |
| **Add an orchestrator mode** | New `cmd_*` in `office_manager.py` + subparser; route to it from `cmd_run`'s no-agent branch (`office_manager.py:161-177`) keyed on a new intent; log its calls (see `core/ae_query_log.py` for the pattern) |
| **Expose a new table to the analyst** | Add it to `_MODULE_TABLES` **and** describe it in `SCHEMA_CONTEXT` (`core/data_analyst.py:37, :76`); if it carries tenant rows, ensure `_filter_scoped_rows` has a scoping key for it |
| **Add an AE Live tool** | Local: add a `@tool` in `_build_local_tools` (decide whether restricted sessions get it). MCP: add a block under `mcp_servers` in llm.json |
| **Add an extractable terms field** | Add to the right `*_FIELDS` list in `SECTION_MAP` **with** a `TARGET_DB`/`OWNER_TABLE` entry and an apply helper branch; the router test enforces the pairing |
