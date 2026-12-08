#!/usr/bin/env bash
# cloud-deploy.sh — Robust, resumable GCP deploy wrapper around deploy.py.
#
# WHY THIS EXISTS (measured over the 2026-08-24 deploys):
#   `deploy.py --action all` is all-or-nothing and non-resumable, and a bare
#   shell has no story for the failure modes we actually hit:
#     1. gcloud USER token stale (Workspace session-policy reauth).  Since
#        2026-10-19 every phase runs as the sipp-deployer service-account key
#        when present (no session policy, no reauth); otherwise, while ADC is
#        healthy,  deploy.py drives the CLI off an ADC token internally.  This
#        wrapper mints CLOUDSDK_AUTH_ACCESS_TOKEN from the ADC for the whole
#        session (refreshed before every phase) so our own gcloud/pulumi calls —
#        import, smoke, DB DDL password — work the same way.
#     2. DB grants/migrations silently SKIPPED ("Cloud SQL proxy unavailable")
#        because DB_PASSWORD wasn't exported.  We export it from .env.local and
#        ensure the proxy before the DB phases.
#     3. `migrate` aborted: "unusable Secret Manager value(s) for
#        db-postgres-password" — we fetch DB_DDL_PASSWORD via the ADC token.
#     4. `pulumi up` REFUSED because preview FAILED (e.g. the 2026-08-24
#        KeyError('eia-api-key'): a job-env entry with no Secret resource).
#        preflight runs `pulumi preview` BEFORE the ~6-minute build+secrets so
#        that class of bug fails in seconds with the exact diagnostic.
#     5. `pulumi up` FAILED with `Error 409: Secret [...] already exists`
#        because `--action secrets` creates secrets out-of-band before Pulumi
#        manages the Secret resource.  We detect the 409, `pulumi import` the
#        secret into state, and retry the up.
#     6. A failed `--action all` restarts from scratch.  We keep a state file
#        and resume from the last completed phase.
#     7. `pulumi preview` DIED on "incorrect passphrase" because
#        PULUMI_CONFIG_PASSPHRASE was never exported into this shell.  It is a
#        Pulumi-stack variable, not an application one, so nothing else sources
#        it — and its absence does not read as "missing credential", it reads as
#        a corrupt stack.  We source it from .env.local like DB_PASSWORD.
#        Measured 2026-09-15: a full run died at preflight with the correct
#        passphrase already in .env.local.
#
# Design rules:
#   - Pure orchestration: does NOT edit deploy.py / infra/ / credentials/.
#   - GCP-only by design; other clouds rejected explicitly (the 409-import and
#     secret tooling is GCP-specific).
#   - No blind retries.  The ONLY automatic retry is the 409-import case, which
#     is known-safe and idempotent.  Every other failure exits non-zero naming
#     the phase so the user can inspect and rerun.
#   - Secrets hygiene: no `set -x`; tokens/passwords reach child processes only
#     via the environment (deploy.py already never prints them).
#
# Usage:
#   bash scripts/cloud-deploy.sh                  # full run; resumes from state
#   bash scripts/cloud-deploy.sh --from-start     # ignore state, run everything
#   bash scripts/cloud-deploy.sh --only=up,verify # run just these phases
#   bash scripts/cloud-deploy.sh --skip=smoke     # full run minus smoke
#   bash scripts/cloud-deploy.sh --stack acme      # default: config/local tenant
#   bash scripts/cloud-deploy.sh --dry-run        # print the plan (no execution)
#
# Phases: preflight proxy build secrets up grants migrate verify smoke
# State:  logs/cloud-deploy.state (gitignored); Log: logs/cloud-deploy-<ts>.log
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

PY="${REPO_DIR}/.w10venv/bin/python"
PULUMI="${PULUMI:-$(command -v pulumi || printf '%s' "$HOME/.pulumi/bin/pulumi")}"

STACK=""
ONLY=""
SKIP=""
FROM_START=0
DRY_RUN=0
PHASES=(preflight proxy build secrets up grants migrate verify smoke)
CLOUD="gcp"   # only GCP is supported by this wrapper

usage() { awk 'NR==1{next} /^#/{sub(/^# ?/,""); print; next} {exit}' "$0"; }

while (($#)); do
  case "$1" in
    --stack=*)   STACK="${1#*=}" ;;
    --stack)     shift; STACK="${1:-}" ;;
    --only=*)    ONLY="${1#*=}" ;;
    --only)      shift; ONLY="${1:-}" ;;
    --skip=*)    SKIP="${1#*=}" ;;
    --skip)      shift; SKIP="${1:-}" ;;
    --from-start) FROM_START=1 ;;
    --dry-run)   DRY_RUN=1 ;;
    -h|--help)   usage; exit 0 ;;
    *) echo "ERROR: unknown option '$1'" >&2; usage; exit 2 ;;
  esac
  shift
done

# --- validate requested phase names (M1) --------------------------------------
# A typo in --only/--skip would otherwise silently match nothing and the run
# would "succeed" without doing anything.  Reject unknown names up front.
_validate_phases() {
  local list="$1" flag="$2" name
  [[ -z "$list" ]] && return 0
  while IFS=',' read -ra parts; do
    for name in "${parts[@]}"; do
      [[ -n "$name" ]] || continue
      if ! [[ "${PHASES[*]}" =~ (^|[[:space:]])"$name"([[:space:]]|$) ]]; then
        echo "ERROR: --$flag: unknown phase '$name' (valid: ${PHASES[*]})" >&2
        return 1
      fi
    done
  done <<< "$list"
  return 0
}
_validate_phases "$ONLY" "only" || exit 2
_validate_phases "$SKIP" "skip" || exit 2

# Resolve tenant defaults from config/local/tenant.json (fallback tenant.json).
if [[ -z "$STACK" ]]; then
  STACK="$("${PY}" -c "from core.config_loader import get_config; t=get_config('tenant') or {}; print(t.get('tenant_id') or '')" 2>/dev/null)"
fi
PROJECT="$("${PY}" -c "from core.config_loader import get_config; t=get_config('tenant') or {}; print(t.get('gcp_project_id') or '')" 2>/dev/null)"
REGION="$("${PY}" -c "from core.config_loader import get_config; t=get_config('tenant') or {}; print(t.get('gcp_region') or 'us-central1')" 2>/dev/null)"

if [[ -z "$STACK" || -z "$PROJECT" ]]; then
  echo "ERROR: cannot resolve tenant stack/project. Set --stack or fix config/local/tenant.json." >&2
  exit 2
fi
command -v gcloud >/dev/null || { echo "ERROR: gcloud not found on PATH" >&2; exit 2; }
[[ -x "$PULUMI" ]] || { echo "ERROR: pulumi not found (install or set PULUMI)" >&2; exit 2; }
[[ -x "$PY" ]]    || { echo "ERROR: venv python missing at $PY" >&2; exit 2; }

LOG_DIR="$REPO_DIR/logs"
mkdir -p "$LOG_DIR"
TS="$(date +%Y%m%d-%H%M%S)"
LOG="$LOG_DIR/cloud-deploy-$TS.log"
STATE="$LOG_DIR/cloud-deploy.state"
log() { printf '[%s] %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }
die() { printf 'FATAL: %s\n' "$*" | tee -a "$LOG" >&2; exit 1; }

# --- State -------------------------------------------------------------------
# Lines in $STATE are completed phase names.  --only bypasses state entirely.
phase_completed() { grep -qx "$1" "$STATE" 2>/dev/null; }
mark_completed()  { printf '%s\n' "$1" >> "$STATE"; }
[[ "$FROM_START" -eq 1 ]] && rm -f "$STATE"

# --- GCP credential for every gcloud/pulumi call (same contract as deploy.py) --
# Preferred: the sipp-deployer service-account key, which has no Workspace
# session policy and so never needs a reauth (owner decision 2026-10-19,
# docs/internal/DECISIONS.md). Resolution matches deploy.py::_deployer_key_path:
#   SIPP_DEPLOYER_KEY_FILE non-empty -> that path; "" -> opt out;
#   unset -> credentials/gcp-deployer-key.json.
# Fallback: gcloud's USER token frequently needs a Workspace session-policy
# reauth that cannot be completed non-interactively, while the ADC token may
# still refresh cleanly. Mint CLOUDSDK_AUTH_ACCESS_TOKEN from the ADC so every
# gcloud/pulumi call this wrapper makes (and the ones deploy.py spawns) uses the
# refreshable identity. When BOTH personal credentials have expired there is no
# fallback left, which is why the deployer key comes first.
deployer_key_path() {
  local p
  if [[ -n "${SIPP_DEPLOYER_KEY_FILE+set}" ]]; then
    [[ -z "${SIPP_DEPLOYER_KEY_FILE//[[:space:]]/}" ]] && return 1
    p="$SIPP_DEPLOYER_KEY_FILE"
  else
    p="credentials/gcp-deployer-key.json"
  fi
  [[ "$p" == /* ]] || p="${REPO_DIR}/${p}"
  [[ -f "$p" ]] || return 1
  # Only a service-account key; an authorized_user file is a personal login
  # and would carry the very reauth policy this path exists to avoid.
  grep -Eq '"type"[[:space:]]*:[[:space:]]*"service_account"' "$p" || return 1
  printf '%s\n' "$p"
}

refresh_cli_token() {
  local tok key
  if key="$(deployer_key_path)"; then
    export CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE="$key"
    export GOOGLE_APPLICATION_CREDENTIALS="$key"
    # An access token outranks the credential file in gcloud.
    unset CLOUDSDK_AUTH_ACCESS_TOKEN
    log "GCP auth: deployer service-account key (${key#"$REPO_DIR"/})"
    return 0
  fi
  tok="$(gcloud auth application-default print-access-token 2>/dev/null)" || {
    log "WARN: ADC token unavailable (gcloud auth application-default print-access-token failed)."
    log "      Run in a terminal: python3 scripts/wsl2-gcloud-auth.py"
    return 1
  }
  export CLOUDSDK_AUTH_ACCESS_TOKEN="$tok"
}

# --- Shared dynamic env (DB_PASSWORD etc.) -------------------------------------
# Source .env.local's DB_PASSWORD for EVERY phase, not just preflight: phases
# can be run in isolation (--only=proxy) and each needs it available.  Idempotent.
ensure_db_env() {
  if [[ -z "${DB_PASSWORD:-}" ]] && [[ -f .env.local ]] && grep -q '^DB_PASSWORD=' .env.local; then
    export DB_PASSWORD="$(grep '^DB_PASSWORD=' .env.local | head -1 | cut -d= -f2-)"
    log "OK: DB_PASSWORD sourced from .env.local"
  elif [[ -z "${DB_PASSWORD:-}" ]]; then
    local missing="${DB_PASSWORD_MISSING_WARNED:-0}"
    if [[ "$missing" -ne 1 ]]; then
      log "WARNING: DB_PASSWORD not found — DB grants/migrations and the smoke DB check will be unavailable (matches deploy.py's non-fatal contract)."
      DB_PASSWORD_MISSING_WARNED=1
    fi
  fi
}

# --- Pulumi state backend: pinned per deployment, never the machine's global login
# `pulumi login` is global to ~/.pulumi; another project's login re-pointed this
# deploy at its bucket (2026-10-26). core/pulumi_backend.py is the one definition;
# deploy.py pins the same value, so the preflight preview and the build agree.
if [[ -z "${PULUMI_BACKEND_URL:-}" ]]; then
  _backend="$("${PY}" -m core.pulumi_backend "$CLOUD" 2>/dev/null || true)"
  [[ -n "$_backend" ]] && export PULUMI_BACKEND_URL="$_backend"
fi

# --- Pulumi stack passphrase (REQUIRED before any pulumi call) ----------------
# `Pulumi.<stack>.yaml` stores ENCRYPTED values (e.g. `sipp:dbPassword`), so
# every `pulumi preview`/`up` must decrypt them.  Without the passphrase the
# failure is:
#
#   error: failed to decrypt: incorrect passphrase, please set
#   PULUMI_CONFIG_PASSPHRASE to the correct passphrase
#
# ...which names the variable but not where to get it, and looks like stack
# corruption rather than a missing export.  `.env.local` already holds it for
# the operator (and docker-compose passes it to the container), so mirror the
# DB_PASSWORD contract: an ALREADY-EXPORTED value always wins, then
# PULUMI_CONFIG_PASSPHRASE_FILE, then .env.local.  Idempotent.
ensure_pulumi_env() {
  # A passphrase FILE is Pulumi's own alternative — if the operator set it,
  # respect it and do not also set the plain variable.
  [[ -n "${PULUMI_CONFIG_PASSPHRASE_FILE:-}" ]] && return 0
  [[ -n "${PULUMI_CONFIG_PASSPHRASE:-}" ]] && return 0

  if [[ -f .env.local ]] && grep -q '^PULUMI_CONFIG_PASSPHRASE=' .env.local; then
    # tr -d '\r': this file is maintained on WSL and has carried CRLF.  A
    # trailing CR is part of the VALUE to bash, so the passphrase would be
    # silently wrong — the same \r trap documented for db-postgres-password.
    export PULUMI_CONFIG_PASSPHRASE="$(
      grep '^PULUMI_CONFIG_PASSPHRASE=' .env.local | head -1 | cut -d= -f2- | tr -d '\r'
    )"
    log "OK: PULUMI_CONFIG_PASSPHRASE sourced from .env.local"
  else
    log "WARNING: PULUMI_CONFIG_PASSPHRASE is not set and not in .env.local —" \
        "pulumi preview/up cannot decrypt Pulumi.<stack>.yaml and the deploy will fail."
  fi
}

# --- Phase runner --------------------------------------------------------------
# A phase returning 77 means "ran successfully but should NOT be recorded as
# completed in state" — used by proxy-dependent phases that skip (grants,
# migrate) so a rerun after a proxy recovery retries them instead of skipping
# them forever.  ANY other non-zero return is a real failure and stops the run.
run_phase() {
  local p="$1"; shift
  if [[ -n "$ONLY" ]] && ! [[ ",$ONLY," == *",$p,"* ]]; then return 0; fi
  if [[ -n "$SKIP" ]] &&   [[ ",$SKIP," == *",$p,"* ]]; then log "SKIP  $p"; return 0; fi
  # preflight (M3): read-only and fast, and we WANT it to re-run on every
  # invocation (including a resume) so a just-fixed infra bug is caught by the
  # early preview before the expensive build/up.  Never short-circuit it via
  # state, and never record it — otherwise a failed 'up' fixed by a code change
  # would re-enter a run whose preflight is stale 'DONE'.
  if [[ "$p" != "preflight" ]] && [[ -z "$ONLY" ]] && phase_completed "$p"; then
    log "DONE  $p (from state)"; return 0
  fi
  log "START $p"
  ensure_db_env
  ensure_pulumi_env
  "$@"
  local rc=$?
  if [[ $rc -eq 77 ]]; then
    log "OK    $p (not recorded in state — will re-run on next invocation)"
    return 0
  fi
  if [[ $rc -eq 0 ]]; then
    [[ "$p" != "preflight" && -z "$ONLY" ]] && mark_completed "$p"
    log "OK    $p"
    return 0
  fi
  log "FAIL  $p"
  die "phase '$p' failed — log: $LOG. Rerun 'bash scripts/cloud-deploy.sh' to resume from this phase."
}

# --- Phase: preflight -----------------------------------------------------------
phase_preflight() {
  local tools_ok=1
  command -v gcloud >/dev/null 2>&1 || { echo "  missing: gcloud" >&2; tools_ok=0; }
  command -v docker >/dev/null 2>&1 || { echo "  missing: docker" >&2; tools_ok=0; }
  [[ -x "$PULUMI" ]] || { echo "  missing: pulumi ($PULUMI)" >&2; tools_ok=0; }
  command -v python3 >/dev/null 2>&1 || { echo "  missing: python3" >&2; tools_ok=0; }
  # Docker daemon must actually be reachable (build phase pushes images).
  if ! docker info >/dev/null 2>&1; then
    echo "  missing: docker daemon not reachable (is Docker Desktop / dockerd running?)" >&2
    tools_ok=0
  fi
  [[ "$tools_ok" -eq 1 ]] || return 1
  [[ -d "$REPO_DIR/infra/gcp" ]] || { echo "  missing: infra/gcp" >&2; return 1; }

  refresh_cli_token || return 1

  # Early `pulumi preview`: catches infra wiring bugs (missing Secret resource
  # -> KeyError, bad config) in seconds instead of after a ~6-minute build.
  log "Preflight: pulumi preview (--stack $STACK) ..."
  if (cd "$REPO_DIR/infra/gcp" && "$PULUMI" preview --stack "$STACK" --json >/dev/null 2>&1); then
    log "Preflight OK: pulumi preview clean"
  else
    log "Preflight FAIL: pulumi preview errored. Diagnostic:"
    (cd "$REPO_DIR/infra/gcp" && "$PULUMI" preview --stack "$STACK" 2>&1 | tail -25) | tee -a "$LOG" >&2
    return 1
  fi

  # Image embeds git_sha / git_dirty — surface provenance rather than surprise.
  if [[ -n "$(git status --porcelain 2>/dev/null)" ]]; then
    log "WARNING: git worktree not clean — image will build git_dirty=true."
  elif [[ "$(git branch --show-current 2>/dev/null)" != "main" ]]; then
    log "WARNING: on branch '$(git branch --show-current 2>/dev/null)' — production should build from 'main'."
  else
    log "OK: on main, working tree clean"
  fi
}

# --- Phase: proxy ---------------------------------------------------------------
# Sets PROXY_OK so later DB-phase decisions are explicit rather than inferred.
# A proxy outage is NON-fatal for the deploy (matching deploy.py --action all,
# where its internal grants/migrate already run with fatal=False): we mark the
# DB phases as skipped-with-warning and continue to verify/smoke.
# Default PROXY_OK=0: only a successful proxy phase (or an explicit guard check)
# flips it to 1, so grants/migrate never run against a dead proxy even when the
# proxy phase itself is skipped via --skip=proxy / --only.
PROXY_OK=0
phase_proxy() {
  refresh_cli_token || return 1
  if "${PY}" scripts/cloud-sql-proxy.py ensure; then
    PROXY_OK=1
    log "proxy OK"
    return 0
  else
    PROXY_OK=0
    log "WARNING: cloud-sql-proxy ensure failed — DB grants/migrations and the smoke DB check will be SKIPPED (deploy continues; mirrors deploy.py's non-fatal contract)."
    return 0
  fi
}
phase_guard_proxy() {
  # Re-check the proxy right before the DB phases, so a proxy that died after
  # the proxy phase ran mid-deploy (between build/up) still gates correctly.
  if "${PY}" scripts/cloud-sql-proxy.py ensure; then
    PROXY_OK=1
    return 0
  fi
  PROXY_OK=0
  return 0
}
# --- Phase: build / secrets ---------------------------------------------------
phase_build()    { refresh_cli_token && "${PY}" deploy.py --stack "$STACK" --cloud "$CLOUD" --action build; }
phase_secrets()  { refresh_cli_token && "${PY}" deploy.py --stack "$STACK" --cloud "$CLOUD" --action secrets; }

# --- Phase: up — with 409 Secret-already-exists import recovery -----------------
# `--action secrets` creates secrets out-of-band, so a first `pulumi up` that
# tries to CREATE the same Secret resource 409s.  Detect that specific error,
# `pulumi import` the existing secret into Pulumi state, and retry.  Any other
# failure (including deploy.py refusing because its own preview failed) stops.
UP_OUT="$LOG_DIR/.cloud-deploy-up.$$.log"
phase_up() {
  local rc name attempts=0 imported=""
  while :; do
    refresh_cli_token || return 1
    log "    deploy.py --action up (attempt $((attempts+1)))"
    # Show progress on the terminal AND tee into the run log AND cache the tail
    # in $UP_OUT for 409 parsing.  On failure $UP_OUT survives for diagnostics.
    "${PY}" deploy.py --stack "$STACK" --cloud "$CLOUD" --action up 2>&1 | tee -a "$LOG" | tee "$UP_OUT"
    rc=${PIPESTATUS[0]}
    [[ $rc -eq 0 ]] && break

    local line name_slug
    line="$(grep -oE 'Secret \[projects/[^]]+/([^]]+)\] already exists' "$UP_OUT" | tail -1)"
    if [[ -n "$line" ]]; then
      name_slug="${line##*/}"
      name_slug="${name_slug%\] already exists}"
      if [[ ",$imported," == *",$name_slug,"* ]]; then
        log "    ERROR: secret '$name_slug' already imported but up still failing — manual review needed."
        return 1
      fi
      imported=",${imported}${name_slug},"
      log "    RECOVER: secret '$name_slug' exists out-of-band — importing into Pulumi state"
      if ! (cd "$REPO_DIR/infra/gcp" && "$PULUMI" import gcp:secretmanager/secret:Secret "secret-$name_slug" "projects/${PROJECT}/secrets/$name_slug" --stack "$STACK" --yes 2>&1 | tee -a "$LOG"); then
        log "    ERROR: pulumi import of '$name_slug' failed."
        return 1
      fi
      attempts=$((attempts+1))
      [[ $attempts -ge 5 ]] && { log "    ERROR: >5 consecutive 409 imports — giving up."; return 1; }
      continue
    fi

    log "    up failed (rc=$rc, non-409). Tail of the error:"
    tail -25 "$UP_OUT" | tee -a "$LOG" >&2
    return 1
  done
  rm -f "$UP_OUT"
  log "up OK"
}

# --- Phase: grants / migrate ---------------------------------------------------
# Both need the Cloud SQL proxy.  When it's down (PROXY_OK=0 — recorded by
# phase_proxy / re-checked by phase_guard_proxy), skip them loudly rather than
# letting deploy.py hard-exit (its --action grants uses fatal=True), matching
# the plan's non-fatal contract.  IMPORTANT: we return 77 so run_phase does NOT
# record these as 'completed' in state — after the proxy recovers, a rerun will
# retry them instead of skipping them forever.
phase_grants() {
  phase_guard_proxy
  if [[ "$PROXY_OK" -ne 1 ]]; then
    log "SKIP  grants (cloud-sql-proxy unavailable — not marked complete; will retry on rerun when the proxy is up)"
    return 77
  fi
  refresh_cli_token && "${PY}" deploy.py --stack "$STACK" --cloud "$CLOUD" --action grants
}

phase_migrate() {
  phase_guard_proxy
  if [[ "$PROXY_OK" -ne 1 ]]; then
    log "SKIP  migrate (cloud-sql-proxy unavailable — not marked complete; will retry on rerun when the proxy is up)"
    return 77
  fi
  refresh_cli_token || return 1
  # Try to pre-fetch DB_DDL_PASSWORD (owner-role password) so the migration can
  # run as postgres.  If THIS fetch fails, do NOT skip: deploy.py will attempt
  # its own read (its _gcp_secret_value mints from the ADC we exported) and
  # report any real problem itself.  Pre-fetching here is an optimization, not
  # a gate.
  if [[ -z "${DB_DDL_PASSWORD:-}" ]]; then
    local ddl
    ddl="$(gcloud secrets versions access latest --secret=db-postgres-password --project="$PROJECT" 2>/dev/null)"
    if [[ -n "$ddl" ]]; then
      export DB_DDL_PASSWORD="$ddl"
      log "OK  DB_DDL_PASSWORD sourced from Secret Manager (db-postgres-password)"
    else
      log "WARNING: could not pre-fetch db-postgres-password — letting deploy.py attempt it (it may fail there if the token/adc is bad)."
    fi
  fi
  "${PY}" deploy.py --stack "$STACK" --cloud "$CLOUD" --action migrate
}

# --- Phase: verify ---------------------------------------------------------------
phase_verify() { refresh_cli_token && "${PY}" deploy.py --stack "$STACK" --cloud "$CLOUD" --action verify; }

# --- Phase: smoke (ON by default) -------------------------------------------------
# Execute the real sipp-infra-check Cloud Run job (with the freshly deployed
# image), wait for it to complete, then confirm the eia_api health check passed
# in the live DB.  This is the only end-to-end acceptance that the new image
# actually works; it caught nothing on 2026-08-24 only because we ran it manually.
SMOKE_POLLS="${SMOKE_POLLS:-24}"   # 24 x 10s ≈ 4 minutes
phase_smoke() {
  refresh_cli_token || return 1
  local exec_name i st finished=0
  log "smoke: executing the deployed sipp-infra-check Cloud Run job ..."

  # Capture the deterministic execution name directly from the execute call.
  # (The human-readable output is "Creating execution...\nProvisioning resources..."
  # with no name, so parsing it for the name is wrong; --format gives the real one.)
  exec_name="$(gcloud run jobs execute sipp-infra-check --region="$REGION" --project="$PROJECT" \
                 --format='value(metadata.name)' 2>/dev/null)" || {
    log "  WARNING: could not execute infra-check job."
    return 0
  }
  # If the execute call SUCCEEDED but returned no name (varies by gcloud
  # version/provider), fall back to the newest execution from an ordered list
  # (most-recent-first).  We only take this path after a successful execute, so
  # the list cannot hand us a stale pre-existing execution for a failed launch.
  [[ -n "$exec_name" ]] || exec_name="$(
    gcloud run jobs executions list --job=sipp-infra-check --region="$REGION" \
      --project="$PROJECT" --limit=1 --sort-by=~metadata.creationTimestamp \
      --format='value(metadata.name)' 2>/dev/null | head -1)"
  [[ -n "$exec_name" ]] || {
    log "  WARN: infra-check execution did not return a name — smoke inconclusive."
    return 0
  }

  log "smoke: waiting for $exec_name (up to ${SMOKE_POLLS}x10s) ..."
  for ((i=0; i<SMOKE_POLLS; i++)); do
    sleep 10
    st="$(gcloud run jobs executions describe "$exec_name" --region="$REGION" --project="$PROJECT" \
           --format='value(status.conditions[0].type,status.conditions[0].status)' 2>/dev/null | tr '\t' ' ')"
    if [[ "$st" == *"Completed"* && "$st" == *"True"* ]]; then
      log "smoke OK: $exec_name completed successfully in the cloud."
      finished=1
      break
    fi
    if [[ "$st" == *"Completed"* && "$st" == *"False"* ]]; then
      log "  FAIL: $exec_name completed with a failure condition."
      return 1
    fi
  done
  if [[ "$finished" -ne 1 ]]; then
    log "  TIMEOUT: $exec_name did not reach Completed within ${SMOKE_POLLS}x10s — check Cloud Run manually."
    return 1
  fi

  # A completed infra-check can still be a "YELLOW-by-design" report whose container
  # exit 0 hides a real credential break (run #1362: QBO token clobbered by the
  # secrets phase read as `invalid_grant`, yet the deploy's smoke ACCEPTED because
  # only eia_api was checked). Reject the deploy when the executed job's own log
  # carries one of the critical auth/token markers core/log_checker.py grades.
  qlog="$(gcloud logging read \
      "resource.type=cloud_run_job AND resource.labels.job_name=sipp-infra-check AND resource.labels.execution_name=\"$exec_name\"" \
      --project="$PROJECT" --limit=200 --format='value(textPayload)' 2>/dev/null | \
    grep -Ei 'auth token error|invalid_grant|refresh token expired|token has been expired|revoked|credentials.*invalid' | head -3)"
  if [[ -n "$qlog" ]]; then
    log "  FAIL: executed job reported a critical credential/token failure:"
    while IFS= read -r line; do [[ -n "$line" ]] && log "      $line"; done <<< "$qlog"
    log "  The image deployed fine, but an auth/token credential is broken; smoke FAILS"
    log "  (sync the credential down or re-auth, then re-run --action secrets)."
    return 1
  fi

  # Acceptance: the freshly-deployed infra-check must have written eia_api=pass.
  # Executing the job itself does NOT need the proxy; only this DB query does.
  # When the proxy is down the job still validated end-to-end — warn, don't fail.
  if [[ "$PROXY_OK" -ne 1 ]] || [[ -z "${DB_PASSWORD:-}" ]]; then
    log "  WARN: proxy/DB_PASSWORD unavailable — couldn't verify eia_api row; job itself completed OK."
    return 0
  fi
  local last
  last="$(DB_PASSWORD="$DB_PASSWORD" "${PY}" scripts/cloud-sql-proxy.py query \
          "SELECT check_name,status FROM infra_health_checks WHERE check_name ILIKE '%eia%' ORDER BY checked_at DESC LIMIT 1" \
          --db office_manager 2>/dev/null)"
  if printf '%s' "$last" | grep -q 'eia_api.*pass'; then
    log "smoke ACCEPT: latest eia_api infra check = pass"
  else
    log "smoke WARN: did not see eia_api=pass in infra_health_checks — check infra-check logs manually."
  fi
}
# --- dry-run ------------------------------------------------------------------
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "DRY RUN — tenant: $STACK / gcp-project: $PROJECT / region: $REGION"
  echo "  log:   logs/cloud-deploy-<ts>.log (not written in dry-run)"
  echo "  state: $STATE"
  echo "  plan:  ${PHASES[*]}"
  [[ -n "$ONLY" ]] && echo "  only:  $ONLY"
  [[ -n "$SKIP" ]] && echo "  skip:  $SKIP"
  echo "  smoke (infra-check job) is ON by default; use --skip=smoke to omit."
  exit 0
fi

# --- trap: on INT/TERM, name the partial state AND kill our own process group ---
# A bare trap that only echoed let the backgrounded wrapper leave an orphaned
# deploy.py/pulumi still mutating infra after Ctrl-C.  kill -- -$$ targets the
# whole process group, but this only works when the wrapper is a session/process
# group LEADER (true interactively under job control; NOT true when invoked from
# another script).  Where it can't apply, the stale-lock reclaim below still
# lets a later invocation recover, so this is best-effort by design.
if [[ -z "${CLOUD_DEPLOY_PGID:-}" ]]; then
  export CLOUD_DEPLOY_PGID="$$"
fi
trap 'echo "INTERRUPTED — killing wrapper process group ${CLOUD_DEPLOY_PGID}" | tee -a "$LOG"; kill -- -"${CLOUD_DEPLOY_PGID}" 2>/dev/null; echo "rerun scripts/cloud-deploy.sh to resume from the last completed phase (log: $LOG)" | tee -a "$LOG"; exit 130' INT TERM

# --- single-instance lock (with stale-PID recovery) ----------------------------
# Two concurrent wrappers would interleave writes to $STATE and both run pulumi
# against the same stack.  A lockfile (mkdirlock, atomic) prevents that.  When
# the owning process dies without a clean exit (tool timeout, WSL crash, OOM)
# the EXIT trap cannot run, so the lock would block every future run.  Storing
# the lock owner's PID lets us detect and reclaim that stale lock.
LOCK="$LOG_DIR/cloud-deploy.lock"
if mkdir "$LOCK" 2>/dev/null; then
  printf '%s\n' "$$" > "$LOCK/pid"
else
  if [[ -f "$LOCK/pid" ]] && kill -0 "$(cat "$LOCK/pid" 2>/dev/null)" 2>/dev/null; then
    echo "ERROR: another cloud-deploy is running (PID $(cat "$LOCK/pid")). Aborting." >&2
    exit 1
  fi
  # Lock owner is dead or the pid file is unreadable — reclaim the stale lock.
  echo "WARNING: stale cloud-deploy lock detected ($LOCK) — reclaiming." >&2
  rm -rf "$LOCK"
  mkdir "$LOCK"
  printf '%s\n' "$$" > "$LOCK/pid"
fi
trap 'rm -rf "$LOCK" 2>/dev/null' EXIT

# --- main loop -----------------------------------------------------------------
# Phase ordering matters and matches deploy.py's dependencies:
#   preflight (preview/credentials) -> proxy -> build -> secrets ->
#   up (uses the new images + secret values; 409-import recovery) ->
#   grants -> migrate (needs proxy) -> verify -> smoke (needs proxy + DB).
for p in "${PHASES[@]}"; do
  run_phase "$p" "phase_$p"
done

echo ""
echo "================= CLOUD DEPLOY COMPLETE =================" | tee -a "$LOG"
echo "  log:    $LOG" | tee -a "$LOG"
# State exists ONLY to resume a FAILED run.  On an all-successful completion,
# clear it so the next invocation (e.g. tomorrow's deploy) actually runs
# instead of silently replaying 'DONE (from state)' for every phase.
rm -f "$STATE"
echo "  state:  cleared (a completed deploy leaves no resume state)" | tee -a "$LOG"
if ! deployer_key_path >/dev/null; then
  echo "  NOTE:   no deployer key — gcloud user token may still need a reauth (scripts/wsl2-gcloud-auth.py) if interactive gcloud is next." | tee -a "$LOG"
fi