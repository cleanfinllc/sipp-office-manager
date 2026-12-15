#!/usr/bin/env bash
# =============================================================================
# run-all-tests.sh — Master test runner for SIPP Office Manager
# =============================================================================
# Prerequisites:
#   - Docker + Docker Compose
#   - Python 3.11+ with psycopg2-binary
#   - Node.js 18+ (for Puppeteer tests)
#   - Chrome/Chromium installed
#
# Usage:
#   bash tests/run-all-tests.sh              # full pipeline
#   bash tests/run-all-tests.sh --skip-build # skip docker build
#   bash tests/run-all-tests.sh --api-only   # API tests only
#   bash tests/run-all-tests.sh --ui-only    # Puppeteer UI tests only
#   bash tests/run-all-tests.sh --keep       # don't tear down Docker
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

SKIP_BUILD=false
API_ONLY=false
UI_ONLY=false
KEEP=false

for arg in "$@"; do
  case $arg in
    --skip-build) SKIP_BUILD=true ;;
    --api-only)   API_ONLY=true ;;
    --ui-only)    UI_ONLY=true ;;
    --keep)       KEEP=true ;;
    --help|-h)
      echo "Usage: bash tests/run-all-tests.sh [--skip-build] [--api-only] [--ui-only] [--keep]"
      exit 0 ;;
  esac
done

COMPOSE_FILE="docker-compose.test.yml"
TIMESTAMP=$(date +%Y%m%d-%H%M%S)
LOG_DIR="$PROJECT_ROOT/tests/logs"
mkdir -p "$LOG_DIR"

log()  { echo -e "${CYAN}[TEST]${NC} $*"; }
ok()   { echo -e "${GREEN}[PASS]${NC} $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
fail() { echo -e "${RED}[FAIL]${NC} $*"; }

TOTAL_PASS=0
TOTAL_FAIL=0

# ── Step 0: Prerequisites check ───────────────────────────────────────────────
log "Checking prerequisites..."

command -v docker >/dev/null 2>&1 || { fail "Docker not found"; exit 1; }
command -v python3 >/dev/null 2>&1 || { fail "Python3 not found"; exit 1; }
command -v node >/dev/null 2>&1 || { fail "Node.js not found"; exit 1; }

# Check .env.local
if [ ! -f .env.local ]; then
  warn "Creating .env.local from .env.local.example..."
  cp .env.local.example .env.local
  warn "EDIT .env.local and set GEMINI_API_KEY, then re-run."
  # Don't exit — GEMINI_API_KEY may not be needed for basic tests
fi

ok "Prerequisites satisfied"

# ── Step 1: Build & Start Docker Stack ────────────────────────────────────────
if [ "$UI_ONLY" = false ]; then
  log "Step 1: Building and starting Docker stack..."

  if [ "$SKIP_BUILD" = false ]; then
    log "Building Docker images (this may take a few minutes)..."
    docker compose -f $COMPOSE_FILE build --no-cache 2>&1 | tail -5
  fi

  log "Starting containers..."
  docker compose -f $COMPOSE_FILE down -v 2>/dev/null || true
  docker compose -f $COMPOSE_FILE up -d 2>&1

  log "Waiting for PostgreSQL to be healthy..."
  for i in $(seq 1 30); do
    if docker compose -f $COMPOSE_FILE exec -T postgres pg_isready -U postgres >/dev/null 2>&1; then
      ok "PostgreSQL is ready"
      break
    fi
    if [ $i -eq 30 ]; then
      fail "PostgreSQL did not become ready in 60s"
      docker compose -f $COMPOSE_FILE logs postgres | tail -20
      exit 1
    fi
    sleep 2
  done

  log "Waiting for Dashboard to be healthy..."
  for i in $(seq 1 30); do
    if curl -sf http://localhost:5050/health >/dev/null 2>&1; then
      ok "Dashboard is healthy"
      break
    fi
    if [ $i -eq 30 ]; then
      fail "Dashboard did not become healthy in 60s"
      docker compose -f $COMPOSE_FILE logs dashboard | tail -30
      exit 1
    fi
    sleep 2
  done

  # ── Step 2: Seed test data ──────────────────────────────────────────────────
  log "Step 2: Seeding test data..."
  python3 tests/seed-test-data.py --reset 2>&1
  if [ $? -eq 0 ]; then
    ok "Test data seeded"
  else
    fail "Failed to seed test data"
    exit 1
  fi
fi

# ── Step 3: Run API Endpoint Tests ───────────────────────────────────────────
if [ "$UI_ONLY" = false ]; then
  log "Step 3: Running API endpoint tests..."
  python3 tests/test_api_endpoints.py 2>&1 | tee "$LOG_DIR/api-tests-${TIMESTAMP}.log"
  API_EXIT=$?
  if [ $API_EXIT -eq 0 ]; then
    ok "API tests passed"
    TOTAL_PASS=$((TOTAL_PASS + 1))
  else
    fail "API tests failed (exit code: $API_EXIT)"
    TOTAL_FAIL=$((TOTAL_FAIL + 1))

    # Debug: show dashboard logs
    warn "Dashboard logs (last 30 lines):"
    docker compose -f $COMPOSE_FILE logs --tail=30 dashboard 2>&1 || true
  fi
fi

# ── Step 4: Install Puppeteer dependencies ───────────────────────────────────
if [ "$API_ONLY" = false ]; then
  log "Step 4: Installing Puppeteer dependencies..."
  cd "$PROJECT_ROOT/tests/puppeteer"
  npm install 2>&1 | tail -5
  cd "$PROJECT_ROOT"
  ok "Puppeteer dependencies installed"

  # ── Step 5: Run Puppeteer UI Tests ──────────────────────────────────────────
  log "Step 5: Running Puppeteer UI tests..."
  HEADLESS=true node tests/puppeteer/test-all.js 2>&1 | tee "$LOG_DIR/ui-tests-${TIMESTAMP}.log"
  UI_EXIT=$?
  if [ $UI_EXIT -eq 0 ]; then
    ok "Puppeteer UI tests passed"
    TOTAL_PASS=$((TOTAL_PASS + 1))
  else
    fail "Puppeteer UI tests failed (exit code: $UI_EXIT)"
    TOTAL_FAIL=$((TOTAL_FAIL + 1))
  fi
fi

# ── Step 6: Teardown ─────────────────────────────────────────────────────────
if [ "$KEEP" = false ] && [ "$UI_ONLY" = false ]; then
  log "Step 6: Tearing down Docker stack..."
  docker compose -f $COMPOSE_FILE down -v 2>&1
  ok "Docker stack stopped and volumes removed"
fi

# ── Summary ───────────────────────────────────────────────────────────────────
echo ""
echo "============================================================"
echo -e " TEST SUITE COMPLETE"
echo "============================================================"
echo -e "  Stages passed: ${GREEN}${TOTAL_PASS}${NC}"
echo -e "  Stages failed: ${RED}${TOTAL_FAIL}${NC}"
echo "  Logs saved to: tests/logs/"
echo "  Screenshots:   tests/screenshots/"
echo "============================================================"

if [ $TOTAL_FAIL -gt 0 ]; then
  exit 1
fi
exit 0