# AGENT_PROTOCOL.md — the autonomous runbook

Follow this exactly. It encodes failure modes this repo has already been burned
by — the whole file is a list of traps with the fix designed in.

## The loop

Every scenario runs four stages. Nothing is "just looked at".

| Stage | What | Evidence you must produce |
|---|---|---|
| 1 — **Drive** | `telemetry.py mark` → execute the scenario steps through Playwright MCP → capture `browser_snapshot`, `browser_console_messages`, `browser_network_requests`, and a screenshot on any assertion miss | marker, snapshot, console/network captures |
| 2 — **Capture** | `telemetry.py correlate` for every non-2xx request and every console error. Record the revision name. | request-log entry + trace + app-log entries + `revision_name` |
| 3 — **Root cause** | Three mandatory checks (below) then localise: stack trace → file, or network path → blueprint handler | evidence for each check |
| 4 — **Patch & verify** | Smallest correct patch, then the verify ladder (`verify.py local` → `revision` → human-gated `promote`) | patch + verification rung + regression test |

## Stage-3 mandatory checks (before touching ANY code)

1. **Provenance.** Read `/health` `build.*`. If `image_git_sha` differs from the
   branch under investigation, the failure may be code that no longer exists.
   Run records carry `runs.code_version`, so a past failure names its own image.
   **Never read a `stale: null` as "fresh" — it means "cannot compare"** (always
   true inside a container).
2. **Cold start.** `/api/ap/inbox-triage` walks Drive uncached on the first call
   after a revision rollout and can time out. **Retry once** before recording a
   finding.
3. **Precedent.** Grep `CLAUDE.md` and `docs/internal/OPEN_WORK.md` for the symptom.
   Several items there are **deliberate pauses awaiting a human decision** —
   patching one is a regression, not a fix.

## Four deployment facts the corpus encodes (each produces a false finding if ignored)

1. `#splash` overlays the whole page for `splash_duration_ms` (5000 in
   `config/llm.json`, 20000 default in `dashboard/state.py:120`). Every scenario
   starts by waiting it out or removing it. A click before then hits the overlay
   and looks like a dead button.
2. In cloud there is **no SSE**. `POST /api/execute/<agent>` returns
   `{"status":"queued","execution_name":...}` and the popup shows
   `Queued — <execution>` (`dashboard/blueprints/ops.py:279-284`). The `[DONE]`
   sentinel and "Interrupted" exist only on the local path. Confirm completion by
   polling `/api/runs` and `gcloud run jobs executions describe` — never by
   watching `#run-output`.
3. Exactly three navigable URLs: `/`, `/login`, `/run/<id>`. `switchTab()` pushes
   no history. A repro is a **step sequence, never a URL**.
4. `/health` `build.stale` is **tri-state**: `null` means "cannot compare", never
   "fresh".

## Evidence rules

- A finding with browser evidence but no backend evidence is **still a finding**
  (client-side defect) — record it as such, don't discard it.
- Always report `revision_name` with each finding. A defect attributed to the
  wrong revision is the cloud version of this repo's stale-image trap.
- `infra_check`'s exit code is part of its contract: **RED exits 2; YELLOW and
  GREEN both exit 0**. A YELLOW run with failing checks and `rc=0` is CORRECT,
  not a defect. Never "fix" that.

## Patch rules

- **Max 3 patch attempts per finding**, then downgrade it to report-only and
  move on.
- **Never weaken a check to make it pass**: no new `--ignore`/`-k`/`--deselect`,
  no loosened assertion, no `try/except: pass`. This repo has a documented
  history of exactly that hiding real defects.
- **Never patch** `config/local/**`, `credentials/**`, or a database row.
  Application code only — the same line `extract_covenants.py` and
  `report_ticket_identity.py` already draw.
- Every **confirmed** finding gets a deterministic pytest in
  `tests/autonomous/regressions/`, verified **RED against the unpatched
  revision** before the patch and green after. A test that has never been red
  proves nothing. Derive its expectations from the config resolver — never
  tenant literals.

## Verify ladder

| Rung | Command | Proves |
|---|---|---|
| **L1 local** | `verify.py local` — `scripts/local-deploy.sh start` (rebuilds stale images), replay the repro against `:5050` | The patch fixes the behaviour. Dashboard code is identical across targets, so most UI/API defects reproduce here. Fast, free, no production risk. |
| **L2 revision** | `verify.py revision` — deploy `--no-traffic --tag agentfix-<n>`, wait Ready, scan that revision's startup logs | The image boots and imports. Catches the `ModuleNotFoundError` class that L1's bind-mounts hide. |
| **L3 promote** | `verify.py promote` — `gcloud run services update-traffic sipp-dashboard --to-latest`, re-run the repro through IAP, then the full corpus | The fix is live and nothing else broke. |

`verify.py rollback` pins traffic to the prior revision and is printed as a
ready-to-paste command at every step from L2 onward. **L3 is human-gated**:
`promote` refuses without `--confirm`; `--promote-unattended` removes the gate.
Rebuild **both** `dashboard` and `scheduler` — they both bake `core/`.

## The decision engine and convergence (MAX_LOOPS = 3)

`tests/autonomous/orchestrator/decision.py` reviews **every attempt in real time** and
chooses one action: `accept` / `retry` / `remediate` / `escalate` / `stop`. Honour it —
`retry` means run again and patch nothing; `escalate` means record it and do not patch.

**The engine may escalate. It may never clear.** A red or yellow rule verdict cannot be
turned into `accept` or `converged`, whatever the model returns; `decision._clamp()`
enforces it in code and sets `clamped=True` so the attempt is visible in the report. Same
line as `extract_covenants.py` and `report_ticket_identity.py`: an LLM may author a
judgement for a human, it does not decide that a failure was fine.

Two caps, each defined once in `orchestrator/config.py`:

- `MAX_LOOP = 3` — attempts on one component inside a pass
- `MAX_LOOPS = 3` — passes over the whole corpus

**Converged is not a synonym for passed.** `clean` (all green) exits 0; `stalled` (the same
findings came back unchanged) and `report_only` exit 2; `max_loops` exits 3. Never report a
session as converged without naming which.

Without `GEMINI_API_KEY` the engine still decides — heuristically, conservatively, and
**visibly**: every decision carries `source` and `llm_error`, and the CLI prints
`decision engine: DEGRADED` before the corpus runs. A run reviewed by nothing is not a
reviewed run; say so.

## Stop conditions

- **Max 3 patch attempts per finding**, then downgrade to report-only and move on.
- **Never weaken a check to make it pass.**
- **Never patch** `config/local/**`, `credentials/**`, or a database row.
- **Never commit or push.** Changes land in the working tree; the human commits.
- Halt on: `/health` non-200, an IAP 403 (expired token — `session.py --refresh`
  + MCP server restart), or two consecutive L3 rollbacks.

## Session flow

```bash
python3 tests/autonomous/tools/session.py                       # mint token + render config
# start/restart the Playwright MCP server (reads the config AT START)
MARKER=$(python3 tests/autonomous/tools/telemetry.py mark)       # before each scenario
python3 tests/autonomous/tools/telemetry.py correlate --path /api/ap/inbox-triage --since "$MARKER"
python3 tests/autonomous/tools/ledger.py append --session "$SESSION" --scenario ... --severity ...
python3 tests/autonomous/tools/ledger.py report --session "$SESSION"
```

