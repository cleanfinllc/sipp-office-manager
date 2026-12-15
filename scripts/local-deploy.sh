#!/usr/bin/env bash
# local-deploy.sh — Build and start SIPP Office Manager locally via Docker.
#
# Runs from a Linux shell — a WSL2 Ubuntu terminal is the normal case. There is
# no Windows half: the `mydash://` protocol handler, `scripts/register_local_launcher.py`
# and the `:5051` mini-dashboard were deleted in the 2026-07-25 Linux-only
# migration, but this script kept calling them, so every deploy printed a
# registration warning and `purge` silently swallowed a missing-file error.
# Everything now lives in the one Docker dashboard on :5050, and `open` is the
# launcher — it goes through core/browser.py, which launches in a daemon thread
# because on WSL `webbrowser.open()` blocks until the Windows browser exits.
#
# Usage:
#   bash scripts/local-deploy.sh            # build + start
#   bash scripts/local-deploy.sh start      # start without rebuild
#   bash scripts/local-deploy.sh stop       # stop containers (data volume preserved)
#   bash scripts/local-deploy.sh restart    # stop, rebuild, start
#   bash scripts/local-deploy.sh purge      # stop + remove volumes (DELETES the local DB)
#   bash scripts/local-deploy.sh open       # open the dashboard in a browser
#   bash scripts/local-deploy.sh logs       # tail all logs
#   bash scripts/local-deploy.sh status     # show container status + DB target

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

ACTION="${1:-build-start}"

DASHBOARD_URL="http://127.0.0.1:5050"

# Local Services (bank_downloader) drive a HEADED Chromium so a human can
# complete bank MFA, so the containers need the host's X socket. Compose
# interpolates X11_SOCKET_DIR from .env, which is written here because the
# value used to be host-dependent:
#
#   native Linux Docker  → /tmp/.X11-unix
#   Docker Desktop + WSL → /tmp/.X11-unix  (since Docker Desktop 29 / Compose 5)
#
# History: on the Docker Desktop of 2026-08 the daemon ran in its own VM and a
# literal /tmp/.X11-unix resolved to THAT VM's empty directory, so this wrote
# the WSL share form (\\wsl.localhost\<distro>\tmp\.X11-unix) instead. On
# Docker Desktop 29.8 / Compose 5.5 (measured 2026-09-15) that form is REJECTED
# outright ("includes invalid characters for a local volume name") and plain
# distro paths bind-mount correctly from a WSL shell — the X0 socket and the
# ADC key file were both verified readable inside a container. So the plain
# path is now right on both hosts. The ADC key path in .env (GCLOUD_ADC_FILE)
# follows the same rule and is a plain path too.
write_compose_env() {
    local socket_dir display
    display="${DISPLAY:-:0}"
    socket_dir="/tmp/.X11-unix"

    # Rewrite only our own keys; leave anything else in .env untouched.
    local tmp
    tmp="$(mktemp)"
    if [ -f .env ]; then
        # Drop our own header too, or every run appends another copy of it.
        grep -vE '^(X11_SOCKET_DIR|DISPLAY)=|^# Written by scripts/local-deploy.sh' .env > "$tmp" || true
    fi
    {
        echo "# Written by scripts/local-deploy.sh — host display for Local Services."
        echo "X11_SOCKET_DIR=${socket_dir}"
        echo "DISPLAY=${display}"
    } >> "$tmp"
    mv "$tmp" .env

    if ! ls /tmp/.X11-unix/X* >/dev/null 2>&1; then
        echo "    NOTE: no X socket under /tmp/.X11-unix — bank_downloader's headed"
        echo "          browser cannot open. On WSL2 that means WSLg is disabled."
    fi
}

# Build provenance, written to .env so compose can pass it as build args.
# The image bakes it to /app/build-info.json; /health then reports it and every
# run records it. Without this a container left running across a fix keeps
# serving old code and its failures read as live bugs — curtailment run #902
# died on a UniqueViolation three minutes AFTER the fix was committed.
write_build_env() {
    local sha dirty stamp tmp
    sha=$(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)
    if git -C "$REPO_DIR" diff --quiet 2>/dev/null && \
       git -C "$REPO_DIR" diff --cached --quiet 2>/dev/null; then
        dirty=false
    else
        dirty=true
    fi
    stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    tmp="$(mktemp)"
    [ -f .env ] && { grep -vE '^(GIT_SHA|GIT_DIRTY|BUILD_TIME)=' .env > "$tmp" || true; }
    {
        echo "GIT_SHA=${sha}"
        echo "GIT_DIRTY=${dirty}"
        echo "BUILD_TIME=${stamp}"
    } >> "$tmp"
    mv "$tmp" .env
}

# Is a running container built from source older than the working tree?
# Prints a short reason on stdout; returns 0 when STALE, 1 when current/unknown.
#
# Comparing SHAs alone is not enough. With uncommitted changes the SHA is
# unchanged while the code is not, so a container built before an edit reported
# itself current — which is exactly the failure the whole mechanism exists to
# catch. `core/` is baked into the image but `modules/` is bind-mounted, so a
# module importing a brand-new core module fails with ModuleNotFoundError while
# the image still claims to be at HEAD. O&M run #1025 died that way on
# `No module named 'core.email_subject'` while `start` said nothing was stale.
# Read /app/build-info.json from a service's IMAGE, running or not.
#
# `docker compose exec` needs a RUNNING container, so provenance was readable
# only while the service was up — and ensure_fresh_images below skipped anything
# not running. Between them, `start` could not check the one case it exists for:
# a stopped service about to be started from a stale image. Measured 2026-09-01:
# dashboard and scheduler were Exited, so both were skipped and `start` launched
# images built 76 commits behind HEAD while reporting nothing stale.
#
# `run --rm --no-deps` reads the same file from a throwaway container, so a
# stopped service is inspected exactly like a running one.
_build_info() {
    local svc="$1"
    if docker compose ps --status running --services 2>/dev/null | grep -qx "$svc"; then
        docker compose exec -T "$svc" cat /app/build-info.json 2>/dev/null
    else
        docker compose run --rm --no-deps -T --entrypoint cat "$svc" \
            /app/build-info.json 2>/dev/null
    fi
}

image_is_stale() {
    local svc="$1" img_sha img_dirty head_sha info
    info=$(_build_info "$svc")
    img_sha=$(printf '%s' "$info"   | sed -n 's/.*"git_sha":"\([^"]*\)".*/\1/p')
    img_dirty=$(printf '%s' "$info" | sed -n 's/.*"git_dirty":"\([^"]*\)".*/\1/p')
    head_sha=$(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)

    if [ -z "$img_sha" ] || [ "$img_sha" = "unknown" ] || [ "$head_sha" = "unknown" ]; then
        echo "provenance unknown"
        return 1          # can't prove stale; don't rebuild on every start
    fi
    if [ "$img_sha" != "$head_sha" ]; then
        echo "built from ${img_sha}, HEAD is ${head_sha}"
        return 0
    fi
    # Same commit — but uncommitted edits make the SHA meaningless. Either the
    # tree has changed since the build, or the image was itself built dirty and
    # we cannot tell from what.
    if ! git -C "$REPO_DIR" diff --quiet 2>/dev/null || \
       ! git -C "$REPO_DIR" diff --cached --quiet 2>/dev/null; then
        echo "working tree is dirty — image content cannot be verified"
        return 0
    fi
    if [ "$img_dirty" = "true" ]; then
        echo "image was built from a dirty tree"
        return 0
    fi
    echo "current"
    return 1
}

# Rebuild any running service whose image predates HEAD. This is the automatic
# correction: `start` no longer silently runs stale code.
ensure_fresh_images() {
    local svcs=() reasons=() svc reason
    # Every service that bakes core/, whether or not it is currently running:
    # `start`'s whole job is to bring stopped services up, and starting one from
    # a stale image is the failure this check exists to prevent.
    for svc in dashboard scheduler; do
        docker compose config --services 2>/dev/null | grep -qx "$svc" || continue
        if reason=$(image_is_stale "$svc"); then
            svcs+=("$svc")
            reasons+=("$svc: $reason")
        fi
    done
    if [ ${#svcs[@]} -gt 0 ]; then
        echo "==> STALE IMAGE(S) detected — rebuilding before start:"
        for r in "${reasons[@]}"; do echo "    $r"; done
        # Rebuild every stale service, not just the one you happened to notice:
        # dashboard and scheduler both bake core/, and rebuilding only the
        # dashboard is what left the scheduler running without core/email_subject.
        docker compose build "${svcs[@]}"
    fi
}

# Postgres is the only hard prerequisite for migrations; wait for it to report
# healthy before running the schema/migration pass. `docker compose run` itself
# does not honour the service's `depends_on`, so the wait is explicit.
wait_for_postgres() {
    echo "==> Waiting for Postgres to become healthy..."
    for i in $(seq 1 90); do
        if docker compose exec -T postgres pg_isready -U postgres >/dev/null 2>&1; then
            echo "    Postgres ready."
            return 0
        fi
        sleep 2
    done
    echo "ERROR: Postgres did not become ready in time." >&2
    exit 1
}

# Schema/migration integrity on every start, before the dashboard comes up.
# 1. verify_migration_state --stamp — stamps a DB to its disk head ONLY when
#    verify shows zero drift against the canonical split. A fresh volume built
#    by init-db.sh matches, so this lands clean; a long-lived drifted volume
#    fails LOUDLY with instructions instead of silently aborting mid-chain (the
#    0008 failure on the live database).
# 2. db_migrate.py upgrade head — protected by the drift preflight above, so it
#    is a no-op when stamp == head and safe when a real head migration exists.
# When DB_CONTAINER_HOST names a compose service other than the bundled
# postgres (since the W5 cutover it is `cloudsql-proxy`, so local containers
# write to Cloud SQL), that service must be RUNNING before any `docker compose
# run --no-deps` can reach a database. --no-deps exists so a one-shot migration
# does not drag the whole stack up, but it also guarantees the sidecar is
# absent: every DSN then points at an unresolvable host and all five databases
# fail to connect. Found 2026-08-17 by a full local rebuild.
ensure_db_dependency() {
    # Read it from .env, NOT the shell: .env is docker compose's interpolation
    # file and this script never sources it, so ${DB_CONTAINER_HOST} is empty
    # here even when compose resolves it to cloudsql-proxy. Taking the shell
    # value silently defaulted to "postgres" and skipped this whole function,
    # which is why the first fix for the missing sidecar changed nothing.
    local target
    target="$(grep -E '^DB_CONTAINER_HOST=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]')"
    target="${target:-${DB_CONTAINER_HOST:-postgres}}"
    [ "${target}" = "postgres" ] && return 0
    echo "==> DB_CONTAINER_HOST=${target} — starting that service before migrations..."
    docker compose up -d "${target}"
    # The proxy needs a moment to open its listener; without this the first
    # migration attempt races it and fails for a reason that looks like drift.
    local i
    for i in $(seq 1 30); do
        if docker compose exec -T "${target}" true 2>/dev/null \
           || [ "$(docker compose ps -q "${target}" | wc -l)" -gt 0 ]; then
            sleep 2
            return 0
        fi
        sleep 1
    done
    echo "ERROR: ${target} did not start; migrations cannot reach the database." >&2
    exit 1
}

run_migrations() {
    ensure_db_dependency
    echo "==> Verifying migration state (canonical-schema drift guard)..."
    if ! docker compose run --rm --no-deps -T scheduler \
            python3 scripts/verify_migration_state.py --stamp 2>&1; then
        echo "ERROR: migration-state verify failed. Inspect and resolve drift with:" >&2
        echo "  docker compose run --rm --no-deps -T scheduler python3 scripts/verify_migration_state.py" >&2
        exit 1
    fi
    echo "==> Applying Alembic migrations..."
    if ! docker compose run --rm --no-deps -T scheduler \
            python3 scripts/db_migrate.py upgrade head; then
        echo "ERROR: alembic upgrade failed." >&2
        exit 1
    fi
}

check_env() {
    if ! command -v docker >/dev/null 2>&1; then
        echo "ERROR: docker not found on PATH."
        echo "  On WSL2, enable Docker Desktop's WSL integration for this distro,"
        echo "  or install docker.io + docker-compose-plugin inside the distro."
        exit 1
    fi
    if ! docker compose version >/dev/null 2>&1; then
        echo "ERROR: 'docker compose' (v2 plugin) not available."
        exit 1
    fi
    if [ ! -f .env.local ]; then
        echo "ERROR: .env.local not found."
        echo "  Copy .env.local.example to .env.local and fill in values."
        exit 1
    fi
    if ! grep -qE '^GEMINI_API_KEY=.+' .env.local; then
        echo "WARNING: GEMINI_API_KEY is unset in .env.local — routing, review and"
        echo "         Text-to-SQL will fail at run time."
    fi
}

# Host-side Postgres target. Read it from Docker rather than hardcoding: the
# published port has moved before (5433 sits in a Windows Hyper-V dynamic
# port-exclusion range, so docker-compose.yml publishes 15433), and a stale
# literal here sends anyone who copies it to a port nothing listens on.
show_db_target() {
    local hostport
    hostport=$(docker compose port postgres 5432 2>/dev/null || true)
    if [ -n "${hostport}" ]; then
        echo "    Postgres (from host): ${hostport}"
    else
        hostport=$(grep -oE '127\.0\.0\.1:[0-9]+:5432' docker-compose.yml | head -1 | cut -d: -f1,2)
        echo "    Postgres (from host): ${hostport:-not published} (container not running)"
    fi
    echo "    Postgres (in-cluster): postgres:5432  — this is what .env.local DB_HOST should be"
}

open_dashboard() {
    echo "==> Opening ${DASHBOARD_URL}"
    # core/browser.py launches in a daemon thread, so this returns immediately
    # even when the WSL→Windows browser interop keeps its process alive.
    python3 -c "
import sys
sys.path.insert(0, '.')
from core.browser import open_url
if not open_url('${DASHBOARD_URL}'):
    print('    Could not launch a browser — open ${DASHBOARD_URL} manually.')
" 2>/dev/null || echo "    Could not launch a browser — open ${DASHBOARD_URL} manually."
}

print_endpoints() {
    echo "    Dashboard:  ${DASHBOARD_URL}"
    show_db_target
    echo "    Open it:    bash scripts/local-deploy.sh open"
    echo "    Logs:       bash scripts/local-deploy.sh logs"
}

case "$ACTION" in
  build-start|"")
    check_env
    write_compose_env
    write_build_env
    echo "==> Building Docker images..."
    docker compose build --pull
    echo "==> Starting Postgres..."
    docker compose up -d postgres
    wait_for_postgres
    run_migrations
    echo "==> Starting services..."
    docker compose up -d
    echo ""
    echo "==> All services started."
    print_endpoints
    ;;

  start)
    check_env
    write_compose_env
    write_build_env
    ensure_fresh_images
    echo "==> Starting Postgres..."
    docker compose up -d postgres
    wait_for_postgres
    run_migrations
    echo "==> Starting services..."
    docker compose up -d
    echo "==> Services started."
    print_endpoints
    ;;

  stop)
    docker compose down
    echo "==> Services stopped. (postgres data volume preserved)"
    ;;

  purge)
    echo "==> Purging all containers, volumes, and local images..."
    echo "    This will DELETE the local postgres database. Press Ctrl-C to cancel."
    sleep 5
    docker compose down --volumes --rmi local 2>/dev/null || docker compose down --volumes
    echo "==> Purge complete. Local postgres data has been removed."
    ;;

  restart)
    check_env
    write_compose_env
    write_build_env
    docker compose down
    docker compose build --pull
    echo "==> Starting Postgres..."
    docker compose up -d postgres
    wait_for_postgres
    run_migrations
    echo "==> Starting services..."
    docker compose up -d
    echo "==> Services restarted."
    print_endpoints
    ;;

  open)
    open_dashboard
    ;;

  logs)
    docker compose logs -f --tail=100
    ;;

  status)
    docker compose ps
    echo ""
    show_db_target
    if curl -sf "${DASHBOARD_URL}/health" >/dev/null 2>&1; then
        echo "    Dashboard: running (${DASHBOARD_URL})"
    else
        echo "    Dashboard: not reachable — bash scripts/local-deploy.sh start"
    fi
    ;;

  *)
    echo "Usage: $0 [build-start|start|stop|restart|purge|open|logs|status]"
    exit 1
    ;;
esac
