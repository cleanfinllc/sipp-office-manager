#!/usr/bin/env bash
# =============================================================================
# install-git-hooks.sh — make the local CI actually gate commits and pushes.
# =============================================================================
# Git does not version `.git/hooks/`, so a cloned repo has the checks available
# (scripts/local-ci.sh) but nothing that runs them. This links them in.
#
#   bash scripts/install-git-hooks.sh          # install
#   bash scripts/install-git-hooks.sh --check  # report, change nothing
#
# Symlinks are used deliberately: editing scripts/git-hooks/* takes effect
# immediately, with no re-install step to forget.
# =============================================================================
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

CHECK_ONLY=0
[[ "${1:-}" == "--check" ]] && CHECK_ONLY=1

GIT_DIR="$(git rev-parse --git-dir 2>/dev/null)" || {
  echo "ERROR: not a git repository" >&2; exit 2;
}
HOOKS_DIR="$GIT_DIR/hooks"
[[ "$HOOKS_DIR" = /* ]] || HOOKS_DIR="$REPO_DIR/$HOOKS_DIR"

mkdir -p "$HOOKS_DIR"
rc=0

for hook in pre-commit pre-push; do
  src="$REPO_DIR/scripts/git-hooks/$hook"
  dst="$HOOKS_DIR/$hook"

  if [[ ! -f "$src" ]]; then
    echo "MISSING source: scripts/git-hooks/$hook" >&2; rc=1; continue
  fi
  chmod +x "$src"

  if [[ -L "$dst" && "$(readlink "$dst")" == "$src" ]]; then
    echo "OK      $hook -> scripts/git-hooks/$hook"
    continue
  fi

  if [[ "$CHECK_ONLY" -eq 1 ]]; then
    echo "NOT INSTALLED  $hook${dst:+ (currently: $( [[ -e "$dst" || -L "$dst" ]] && echo present || echo absent ))}"
    rc=1
    continue
  fi

  # Never clobber a hook someone else put there without saying so.
  if [[ -e "$dst" || -L "$dst" ]]; then
    cp -p "$dst" "$dst.pre-local-ci" 2>/dev/null || true
    echo "NOTE    existing $hook backed up to $hook.pre-local-ci"
  fi
  ln -sfn "$src" "$dst"
  echo "LINKED  $hook -> scripts/git-hooks/$hook"
done

echo
if [[ "$CHECK_ONLY" -eq 1 ]]; then
  [[ "$rc" -eq 0 ]] && echo "hooks installed." || echo "hooks NOT fully installed — run: bash scripts/install-git-hooks.sh"
  exit "$rc"
fi

echo "Done. Hooks are per-clone (git does not version .git/hooks), so re-run this"
echo "after a fresh clone. Bypass once with --no-verify, or set SKIP_LOCAL_CI=1."
exit "$rc"