#!/usr/bin/env bash
# =============================================================================
# local-ci.sh — this repo's CI, run on THIS machine instead of GitHub Actions.
# =============================================================================
# WHY THIS EXISTS
#   GitHub Actions is billed per minute on a private repository, and this repo's
#   `CI` workflow was already `disabled_manually` on 2026-08-23 after its jobs
#   began aborting in ~4s with "recent account payments have failed or your
#   spending limit needs to be increased". The checks themselves were worth
#   keeping, so they live here now — and they run BEFORE the push rather than
#   after it. Nothing in `.github/workflows/` runs any more.
#
#   Run it by hand, or let the hooks installed by scripts/install-git-hooks.sh
#   run the fast subset on every commit/push.
#
# WHAT IT REPLACES — one phase per former job:
#   ci.yml::test                -> phases: pulumi-syntax, aws-guards, providers, tests
#   ci.yml::lint                -> phase:  lint
#   ci.yml::security-audit      -> phase:  audit
#   secret-scan.yml::gitleaks   -> phase:  secrets
#   secret-scan.yml::config-…   -> phase:  config
#
# TWO BEHAVIOURS THAT DELIBERATELY DIFFER FROM THE GITHUB VERSIONS
#
#   1. `secrets` scans an EXPORT OF THE TRACKED TREE, not the working directory.
#      gitleaks `dir .` was correct on a GitHub runner, which only ever has the
#      checkout. Locally it scans gitignored tenant data too and reported 85
#      "leaks" (measured 2026-09-24) entirely inside `.env*`, `logs/`,
#      `config/local/`, `modules/*/logs/` and `infra/gcp/Pulumi.<stack>.yaml` — all
#      correctly ignored, none of it ever committable. A scanner that is red on a
#      clean tree is one people learn to ignore, so we scan `git archive HEAD`:
#      byte-for-byte what CI would have seen (931 files) and it passes clean.
#
#   2. `tests` is split into its original separate pytest invocations. Merging
#      them into one call does NOT work: modules/ap-checker/tests/conftest.py
#      and tests/conftest.py collide under the same `tests` package name with
#      ImportPathMismatchError. The GitHub workflow had them as separate steps
#      for exactly that reason.
#
# Usage:
#   bash scripts/local-ci.sh                     # every phase
#   bash scripts/local-ci.sh --list              # phase names, in order
#   bash scripts/local-ci.sh --fast              # lint + secrets + config only
#   bash scripts/local-ci.sh --only=lint,config  # just these
#   bash scripts/local-ci.sh --skip=audit        # everything but these
#   bash scripts/local-ci.sh --no-install        # never fetch missing tools
#
# The `audit` phase needs to RESOLVE requirements.txt, which pip-audit does in a
# throwaway stdlib venv (venv.EnvBuilder). Where `ensurepip` is absent — Debian
# and Ubuntu ship it as the separate python3.X-venv package — it falls back to a
# cached `virtualenv` under ~/.cache/. That cache is ~1.4 GB and its first build
# installs the full requirements set, so the first run takes minutes and later
# runs are fast. Override the location with LOCAL_CI_AUDIT_VENV.
#
# Exit code: 0 when no phase FAILED, 1 when any did. SKIPPED phases are printed
# and counted separately — a skip is never reported as a pass.
# =============================================================================
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

# .w10venv is the repo's provisioned test venv (pytest, playwright, requests).
# It was built `--without-pip`, so it runs tests but CANNOT install anything —
# tool installs therefore go through the system interpreter's user site.
PY="$REPO_DIR/.w10venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"
PIP_PY="$(command -v python3 || true)"

# gitleaks is pinned for the same reason the workflow pinned it: resolving
# "latest" through an unauthenticated api.github.com call made the scan fail for
# reasons unrelated to the code (the release CDN 503'd on 2026-08-12 and the API
# then rate-limited), and a secret scanner that goes red at random gets ignored.
GITLEAKS_VERSION="${GITLEAKS_VERSION:-8.30.1}"

# The `audit` phase must RESOLVE requirements.txt, and pip-audit does that inside
# a throwaway stdlib venv — which needs `ensurepip` (the separate python3.X-venv
# package on Debian/Ubuntu). Where that is missing we fall back to `virtualenv`.
# Either way the populated env costs ~1.4 GB, so it is cached OUTSIDE the repo:
# never in the working tree, never something to accidentally commit. Override
# with LOCAL_CI_AUDIT_VENV if you want it elsewhere.
AUDIT_VENV="${LOCAL_CI_AUDIT_VENV:-${XDG_CACHE_HOME:-$HOME/.cache}/sipp-local-ci-audit-venv}"

PHASES=(lint secrets config pulumi-syntax aws-guards providers tests audit)
FAST_PHASES=(lint secrets config)

ONLY=""
SKIP=""
NO_INSTALL=0

pass=0; fail=0; skip=0
declare -a FAILED_PHASES=() SKIPPED_PHASES=()

log()   { printf '[%s] %s\n' "$(date -Is)" "$*"; }
die()   { printf 'FATAL: %s\n' "$*" >&2; exit 2; }
head1() { printf '\n=== %s ===\n' "$*"; }

usage() { sed -n '2,48p' "$0" | sed 's/^# \{0,1\}//'; }

while (($#)); do
  case "$1" in
    --list)        printf '%s\n' "${PHASES[@]}"; exit 0 ;;
    --only=*)      ONLY="${1#*=}" ;;
    --only)        shift; ONLY="${1:-}" ;;
    --skip=*)      SKIP="${1#*=}" ;;
    --skip)        shift; SKIP="${1:-}" ;;
    --fast)        ONLY="$(IFS=,; echo "${FAST_PHASES[*]}")" ;;
    --no-install)  NO_INSTALL=1 ;;
    -h|--help)     usage; exit 0 ;;
    *) die "unknown option '$1' (try --help)" ;;
  esac
  shift
done

# A typo in --only/--skip must not silently match nothing and "pass".
_validate() {
  local list="$1" flag="$2" name
  [[ -z "$list" ]] && return 0
  while IFS= read -r name; do
    [[ -n "$name" ]] || continue
    if ! [[ " ${PHASES[*]} " == *" $name "* ]]; then
      die "--$flag: unknown phase '$name' (valid: ${PHASES[*]})"
    fi
  done < <(tr ',' '\n' <<<"$list")
}
_validate "$ONLY" only
_validate "$SKIP" skip

# ── Tool bootstrap ───────────────────────────────────────────────────────────
# Every tool lands in ~/.local/bin, which is already on PATH here (ruff, npm and
# node live there). Nothing is ever installed into the repo.
install_gitleaks() {
  [[ "$NO_INSTALL" -eq 1 ]] && return 1
  log "installing gitleaks ${GITLEAKS_VERSION} -> ~/.local/bin"
  mkdir -p "$HOME/.local/bin"
  curl -sSfL --retry 3 --retry-delay 2 \
    "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" \
    | tar -xz -C "$HOME/.local/bin" gitleaks
}

ensure_tools() {
  if ! command -v ruff >/dev/null 2>&1; then
    if [[ "$NO_INSTALL" -eq 0 && -n "$PIP_PY" ]]; then
      log "installing ruff (from requirements-dev.txt, the bounded range)"
      "$PIP_PY" -m pip install --user --break-system-packages -q \
        -r "$REPO_DIR/requirements-dev.txt" >/dev/null 2>&1 || true
    fi
    command -v ruff >/dev/null 2>&1 || die "ruff unavailable — pip install -r requirements-dev.txt"
  fi

  if ! command -v gitleaks >/dev/null 2>&1; then
    install_gitleaks >/dev/null 2>&1 || true
    command -v gitleaks >/dev/null 2>&1 || die "gitleaks ${GITLEAKS_VERSION} unavailable (use --no-install to forbid fetching it)"
  fi

  if ! command -v pip-audit >/dev/null 2>&1 && [[ "$NO_INSTALL" -eq 0 && -n "$PIP_PY" ]]; then
    log "installing pip-audit"
    "$PIP_PY" -m pip install --user --break-system-packages -q pip-audit >/dev/null 2>&1 || true
  fi

  log "tools: ruff $(ruff --version 2>/dev/null | awk '{print $2}'), gitleaks $(gitleaks version 2>/dev/null), python $("$PY" --version 2>&1 | awk '{print $2}')"
  command -v pip-audit >/dev/null 2>&1 || log "note: pip-audit unavailable — the audit phase will SKIP"
  return 0
}

# ── Phase runner ─────────────────────────────────────────────────────────────
# run_phase <name> <fn>; a fn returning 77 means SKIPPED (it printed its own
# reason), 0 means PASSED, anything else FAILED.
run_phase() {
  local p="$1"; shift
  if [[ -n "$ONLY" ]] && ! [[ ",$ONLY," == *",$p,"* ]]; then return 0; fi
  if [[ -n "$SKIP" ]] &&   [[ ",$SKIP," == *",$p,"* ]]; then
    printf 'SKIP  %-14s (--skip)\n' "$p"; SKIPPED_PHASES+=("$p (--skip)"); ((skip++)); return 0
  fi
  head1 "$p"
  "$@"
  local rc=$?
  if [[ $rc -eq 77 ]]; then
    printf '\n-> SKIP %s\n' "$p"; SKIPPED_PHASES+=("$p"); ((skip++)); return 0
  fi
  if [[ $rc -eq 0 ]]; then
    printf '\n-> PASS %s\n' "$p"; ((pass++)); return 0
  fi
  printf '\n-> FAIL %s (rc=%d)\n' "$p" "$rc"; FAILED_PHASES+=("$p"); ((fail++)); return 0
}

# ── Phases ───────────────────────────────────────────────────────────────────
phase_lint() {
  # Rule set is pinned in pyproject.toml; requirements-dev.txt bounds the version.
  ruff check .
}

phase_secrets() {
  # Scan exactly what a fresh checkout would contain — see the header note 1.
  #
  # NOTE: cleanup is explicit rather than a `trap ... RETURN`. A RETURN trap fires
  # after the function has already returned, by which time a `local tmp` is out of
  # scope — under `set -u` that is an "unbound variable" fatal, not a warning
  # (measured: it killed the whole run right after this phase reported PASS).
  local tmp rc=0
  tmp="$(mktemp -d)"
  if ! git archive HEAD | tar -x -C "$tmp"; then
    rm -rf "$tmp"
    echo "could not export HEAD"
    return 1
  fi
  local n; n="$(find "$tmp" -type f | wc -l | tr -d ' ')"
  echo "scanning $n tracked files (git archive HEAD) with gitleaks $(gitleaks version 2>/dev/null)"
  # --redact keeps any hit out of the terminal; --exit-code 1 fails on a finding.
  gitleaks dir "$tmp" --config "$REPO_DIR/.gitleaks.toml" --redact --exit-code 1 || rc=$?
  rm -rf "$tmp"
  return $rc
}

phase_config() {
  "$PY" -m pytest tests/test_no_business_data_in_configs.py -q --tb=short
}

phase_pulumi_syntax() {
  # Catches a syntax error in a Pulumi program that no unit test imports.
  local f
  for f in infra/gcp/__main__.py infra/aws/__main__.py infra/aws/aws_joblist.py \
           infra/aws/aws_names.py infra/azure/__main__.py infra/azure/names.py \
           infra/azure/joblist.py deploy.py; do
    "$PY" -c "import ast,sys; ast.parse(open(sys.argv[1]).read()); print('OK  ' + sys.argv[1])" "$f" || return 1
  done
  return 0
}

phase_aws_guards() {
  "$PY" -m pytest tests/unit/test_aws_program_importability.py tests/unit/test_aws_joblist.py -q --tb=short
}

phase_providers() {
  "$PY" -m pytest tests/test_s3_filestore.py tests/test_aws_secrets.py tests/test_litellm_backend.py -q --tb=short
}

phase_tests() {
  # NOT merged with phase_providers: ap-checker's conftest collides with tests/.
  "$PY" -m pytest modules/ap-checker/tests/ -q --tb=short
}

_audit_deep() {
  # The `virtualenv` package installs pip from wheels, so it needs no ensurepip.
  # Cached because populating it costs ~1.4 GB and minutes; later runs are fast.
  local venv="$AUDIT_VENV"
  if ! command -v virtualenv >/dev/null 2>&1; then
    [[ "$NO_INSTALL" -eq 0 && -n "$PIP_PY" ]] || return 1
    "$PIP_PY" -m pip install --user --break-system-packages -q virtualenv >/dev/null 2>&1 || return 1
    command -v virtualenv >/dev/null 2>&1 || return 1
  fi
  if [[ ! -x "$venv/bin/pip" ]]; then
    echo "-- building $venv (one-time; installs the full requirements set)"
    # --no-venv-redirect: virtualenv >= 20.x writes a PEP-832 `.venv` redirect
    # file into the CURRENT DIRECTORY pointing at the environment it just made.
    # This script runs from the repo root, so building the cache there dropped a
    # stray `.venv` file into the working tree (measured 2026-09-24 — it contained
    # the cache dir name). The redirect is only a convenience; the env is used by
    # absolute path here, so nothing depends on it.
    virtualenv -q --no-venv-redirect -p python3 "$venv" || return 1
  fi
  "$venv/bin/pip" install -q --upgrade pip >/dev/null 2>&1 || true
  "$venv/bin/pip" install -q pip-audit || return 1
  "$venv/bin/pip" install -q -r requirements.txt || return 1
  "$venv/bin/pip-audit" --local --strict
}

phase_audit() {
  local rc=0 out
  local venv="$AUDIT_VENV"

  # A cached env from a previous run is both faster AND the full-parity check
  # (it audits the resolved dependency set, like the GitHub job did).
  if [[ -x "$venv/bin/pip-audit" ]]; then
    echo "-- Python dependency CVEs (cached resolved env: $venv)"
    # Re-sync the cache with requirements.txt FIRST. The cached env used to be
    # audited as-is, so it kept auditing the set resolved on the day it was
    # built: a requirements bump could never turn the phase green (2026-10-20:
    # Pillow>=13.0.0 pinned, 12.3.0 still audited), and a requirements change
    # was not audited at all. pip only touches what the new floors require.
    if ! "$venv/bin/pip" install -q -r "$REPO_DIR/requirements.txt" >/dev/null 2>&1; then
      echo "   (could not re-sync the cached env with requirements.txt — auditing it as-is)"
    fi
    "$venv/bin/pip-audit" --local --strict || rc=$?
  else
    echo "-- Python dependency CVEs (pip-audit -r requirements.txt --strict)"
    out="$(pip-audit -r requirements.txt --strict 2>&1)" || rc=$?
    printf '%s\n' "$out" | tail -20

    if [[ $rc -ne 0 ]] && grep -qE 'ensurepip|python3\.[0-9]+-venv|Failing command' <<<"$out"; then
      # pip-audit RESOLVES requirements.txt inside a throwaway stdlib venv, and
      # its builder is `venv.EnvBuilder` (pip_audit._virtual_env) — so
      # `ensurepip` must exist. On Debian/Ubuntu that is the separate
      # `python3.X-venv` package. Without it the audit cannot run AT ALL, which
      # is a TOOLING gap rather than a clean result: never report it as a pass.
      echo
      echo "note: 'ensurepip' is missing (sudo apt install python3.X-venv fixes it);"
      echo "      falling back to a cached virtualenv, which needs no ensurepip."
      if _audit_deep; then
        rc=0
      else
        rc=$?
        echo
        echo "SKIP: neither pip-audit's own venv nor the virtualenv fallback worked."
        echo "      Install one of:  sudo apt install python3.X-venv"
        echo "                       python3 -m pip install --user --break-system-packages virtualenv"
        return 77
      fi
    fi
  fi
  [[ $rc -eq 0 ]] || return $rc

  echo
  echo "-- JS dependency CVEs (npm audit --audit-level=high)"
  npm audit --audit-level=high
}

# ── Main ─────────────────────────────────────────────────────────────────────
echo "local CI — $(basename "$REPO_DIR") @ $(git rev-parse --short HEAD 2>/dev/null || echo '?') $(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
echo "phases:    ${PHASES[*]}"
ensure_tools || exit 2

run_phase lint          phase_lint
run_phase secrets       phase_secrets
run_phase config        phase_config
run_phase pulumi-syntax phase_pulumi_syntax
run_phase aws-guards    phase_aws_guards
run_phase providers     phase_providers
run_phase tests         phase_tests
run_phase audit         phase_audit

echo
echo "==================== LOCAL CI SUMMARY ===================="
printf '  passed:  %d\n' "$pass"
printf '  failed:  %d\n' "$fail"
printf '  skipped: %d\n' "$skip"
[[ ${#FAILED_PHASES[@]}  -gt 0 ]] && printf '  FAILED:  %s\n' "${FAILED_PHASES[*]}"
[[ ${#SKIPPED_PHASES[@]} -gt 0 ]] && printf '  SKIPPED: %s\n' "${SKIPPED_PHASES[*]}"
echo "========================================================="

[[ "$fail" -eq 0 ]] || exit 1
exit 0