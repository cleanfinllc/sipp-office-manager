# Closed-loop test algorithm — SIPP Office Manager Autonomous Orchestrator

## Overview

The orchestrator implements a closed-loop GUI → telemetry → root cause → patch →
redeploy cycle with full autonomy including live-traffic promote.

## Phases

### Phase 0 — Portal health
1. Resolve the dashboard URL for the Pulumi stack
2. Mint an IAP identity token
3. Preflight `GET /health` — assert `status: ok`
4. Record revision/build SHA

### Phase 1 — Agent launch (Phase 2 begins here functionally; Phase 1 is CLI parity)
1. For each agent in scope, launch via GUI trigger or gcloud CLI
2. Poll Cloud Logging by `execution_name` or `trace_id` for completion
3. Assert return code against exit contract
4. Collect stdout/stderr evidence

### Phase 2 — GUI menu sweep (Phase 1 in spec ordering, but implemented as Phase 2)
1. Open Playwright browser with IAP token
2. Navigate to each tab defined in scenario YAML
3. Dismiss splash overlay
4. Wait for page elements to render
5. Collect page errors, console errors, 5xx responses
6. Correlate telemetry for each scenario's expected API paths
7. Take screenshot for evidence

### Phase 3 — Report & escalate
1. Composite verdict: green/yellow/red per component
2. If red and remediable → cycle to remediation
3. Record findings to JSONL ledger
4. Render markdown report

## Remediation loop

```
for i in range(1, MAX_LOOP + 1):
    att = exercise(comp, i, ctx)
    comp.attempts.append(att)
    if att.verdict == "green": break
    if not att.verdict.remediable: break
    if not ctx.remediate: break
    att.remediation = remediate(comp, att, ctx)
    if not att.remediation.applied: break
```

## Deployment ladder

- L0: Build local Docker image
- L1: Redeploy local stack + run repro
- L2: Deploy `--no-traffic` tagged revision
- Gate: Verify revision Ready
- L3: Promote to live traffic
- Watch: Post-promote health monitoring (2 min)
- Rollback: Auto-rollback on health failure
- Halt: Stop after N consecutive rollbacks

## Exit code conventions

- 0: All components passed
- 1: Parity audit found issues
- 2: One or more components failed (remediated or not)

## Safety rails

1. Never deploy to production without a preceding local (L1) pass
2. Never promote without a preceding no-traffic (L2) pass
3. Always capture pre-promote revision for rollback
4. Always watch post-promote health for at least 2 min
5. Halt after 1 consecutive auto-rollback (configurable)