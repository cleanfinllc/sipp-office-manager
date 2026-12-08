# Autonomous harness — operator guide

Four-stage loop against the **production** IAP-fronted Cloud Run dashboard:
**drive → capture telemetry → root-cause → patch and verify**. Cline is the agent
runtime, Playwright MCP is its hands, GCP Cloud Logging is its eyes on the
backend. Spec: `docs/internal/CLINE_PROMPT_AUTONOMOUS_TEST.md`. Runbook:
[AGENT_PROTOCOL.md](AGENT_PROTOCOL.md).

## Prerequisites (all must hold)

1. `python3 scripts/wsl2-gcloud-auth.py` — both `--no-launch-browser` flows
   (the browser-launching forms hang on WSL2) — the
   SA-vs-ADC split is why `scripts/tail_logs.py` exists (`scripts/tail_logs.py:2-11`).
2. `roles/iam.serviceAccountTokenCreator` on `sipp-runner@<project>` for the
   operator; `roles/iap.httpsResourceAccessor` on the runner SA.
3. `IAP_CLIENT_ID` env var, **or** `pulumi config set sipp:iapProgrammaticClientId <id>`
   on the `acme` stack. Google-managed IAP OAuth exposes no client id, so this
   must be a console-created OAuth client — see `deploy.py:513-556`.
4. The runner SA exists as an **active** user in the dashboard's user table
   (IAP auth creates new users inactive and returns 403,
   `dashboard/app.py:217-232`). `test_cloud_deploy.py` passing 31/31 confirms it.
5. Cline on an OpenRouter provider with a strong long-context model. This is a
   **Cline setting** — do NOT set `llm_provider` in `config/llm.json`,
   which configures the product's LLM, not the test agent's. (The orchestrator
   uses separate `autotest_llm_*` scoped keys.)
6. `npx` for `@playwright/mcp@latest` and Chromium (`npx playwright install chromium`).

## MCP wiring

Paste `mcp/cline_mcp_settings.snippet.json` into your Cline MCP config. The
Playwright MCP server reads `mcp/playwright.config.json` **AT START** — that
file is rendered by `session.py` and holds a live credential (gitignored).

## Starting a session

```bash
python3 tests/autonomous/tools/session.py          # mint token, render config, preflight /health
```

Prints the `session_id` that namespaces artifacts, token expiry, and the
`/health` body. Then start/restart the Playwright MCP server.

> ⚠️ **Tokens last ~1 hour and the MCP server reads the config at start.**
> A session longer than that needs `session.py --refresh` **AND an MCP server
> restart**. This is the single most likely confusion — it presents as a
> mid-session **IAP 403**.

## Toolbelt

| Tool | Use |
|---|---|
| `tools/session.py` | open a session; `--refresh` re-mints + rewrites the config |
| `tools/probe.py` | authenticated HTTP without a browser; enforces the mutation allowlist |
| `tools/telemetry.py` | `mark` / `since` / `correlate` — log correlation engine |
| `tools/verify.py` | `local` / `revision` / `promote` / `rollback` ladder (L3 human-gated) |
| `tools/ledger.py` | append-only `findings/<session>.jsonl` + markdown report |

## Scenario corpus

`scenarios/*.yaml` — intent-level journeys (not selector-level). Playwright MCP
resolves elements from the accessibility tree, which is right because dashboard
row action buttons carry no ids (`dashboard/templates/dashboard.html:3106-3147`).

## Convergent loop (LLM decision engine)

```bash
export GEMINI_API_KEY=...     # never into a tracked file
python3 -m tests.autonomous.orchestrator --stack <stack> --phase 0,2 --no-remediate  # report-only
python3 -m tests.autonomous.orchestrator --stack <stack> --phase 0,2 --remediate     # up to 3 passes
```

The orchestrator runs the corpus up to `MAX_LOOPS` (3) times, with the decision engine
reviewing every attempt in real time. Exit codes: **0** converged clean, **2** finished with
failures (`stalled` / `report_only`), **3** ran out of passes with findings still moving,
**1** could not run. `--no-decision-engine` forces the heuristic path.

The engine's LLM is the autotest-scoped one (`autotest_llm_provider` /
`autotest_llm_model` in `config/llm.json`, credentials from `GEMINI_API_KEY`). It is
separate from the product's LLM and cannot perturb Router / Supervisor / DataAnalyst. Full
rationale and the Cline operating prompt: `docs/internal/CLINE_PROMPT_AUTONOMOUS_LOOP.md`.

## Regressions

Every **confirmed** finding produces a deterministic pytest-playwright test in
`regressions/`, marked `@pytest.mark.autonomous`, **written failing-first**
(verified red against the unpatched revision, green after). A test that has
never been red proves nothing.

## Artifacts never enter git

`artifacts/`, `findings/` and the rendered `mcp/playwright.config.json` are
gitignored — production screenshots/logs contain real LLC names and vendor
contacts, and this repo is sanitised for open-source release. Verify with
`git status --porcelain` after every session.

## Safety rails (non-negotiable)

- Mutation allowlist **empty by default**. `probe.py --allow-writes` enables the
  `writes_scratch` tier only (`PUT /api/me/prompts`, `POST /api/storage/scenarios`).
- Agent-execution allowlist = **`{infra_check}`** only. `infra_check`'s exit code
  is part of its contract: **RED exits 2; YELLOW and GREEN exit 0**.
- L3 promote is **human-gated**: `verify.py promote` refuses without `--confirm`;
  `--promote-unattended` removes the gate. Print the rollback command every time.
- Never patch `config/local/**`, `credentials/**`, or a database row.
- Halt the session on: `/health` non-200, an IAP 403, or two consecutive L3 rollbacks.
