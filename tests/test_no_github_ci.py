"""Guard: CI runs on THIS machine, and nothing re-arms GitHub Actions billing.

Why this exists
---------------
GitHub Actions is billed per minute on a private repository. This repo's `CI`
workflow was `disabled_manually` on 2026-08-23 after its jobs began aborting in
~4 seconds with:

    The job was not started because recent account payments have failed or your
    spending limit needs to be increased.

The checks were worth keeping, so they moved to `scripts/local-ci.sh` — which
also means they now run before the push instead of after the pull request.

Two failure modes this pins, both of which are silent:

1. **A workflow file reappears.** Any `.yml`/`.yaml` under `.github/workflows/`
   starts billing again on the next push. Nothing in the repo would fail: the
   cost would simply resume. Hence the hard assertion below.
2. **A phase quietly disappears.** Deleting a phase from `local-ci.sh` looks
   exactly like a green run — the summary just reports one fewer pass. So each
   phase that replaced a former GitHub job is asserted by name, and the two
   semantics that were measured wrong on 2026-09-24 are asserted too:
   `secrets` must scan an EXPORT of the tracked tree (scanning the working
   directory reports 85 "leaks" inside gitignored tenant data), and it must
   still be redacting and failure-exiting.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
LOCAL_CI = ROOT / "scripts" / "local-ci.sh"
HOOKS = ROOT / "scripts" / "git-hooks"
INSTALLER = ROOT / "scripts" / "install-git-hooks.sh"

# Former GitHub job -> the phase that replaced it. Keep in sync with the table in
# .github/workflows/README.md.
REQUIRED_PHASES = {
    "tests": "ci.yml::test — AP Checker suite",
    "providers": "ci.yml::test — provider abstraction suite",
    "pulumi-syntax": "ci.yml::test — Pulumi program AST syntax",
    "aws-guards": "ci.yml::test — W12 AWS guards",
    "lint": "ci.yml::lint — ruff check .",
    "audit": "ci.yml::security-audit — pip-audit + npm audit",
    "secrets": "secret-scan.yml::gitleaks",
    "config": "secret-scan.yml::config-validation",
}


def test_no_github_workflow_files_exist():
    """A workflow file is what re-arms GitHub Actions billing."""
    if not WORKFLOWS.exists():
        return  # directory gone entirely is also fine
    found = sorted(
        p.name for p in WORKFLOWS.iterdir()
        if p.suffix.lower() in {".yml", ".yaml"}
    )
    assert not found, (
        f"GitHub Actions workflows found: {found}. CI is billed per minute on "
        "this private repo and runs locally instead — see scripts/local-ci.sh "
        "and .github/workflows/README.md. Remove the workflow, or if it is "
        "genuinely wanted, delete this test and say so in the commit message."
    )


def test_local_ci_exists_and_is_executable():
    assert LOCAL_CI.is_file(), "scripts/local-ci.sh is the CI now — it is missing"
    assert os.access(LOCAL_CI, os.X_OK), "scripts/local-ci.sh is not executable"


def test_local_ci_declares_every_phase_that_replaced_a_github_job():
    src = LOCAL_CI.read_text(encoding="utf-8")
    listed = re.search(r"^PHASES=\(([^)]*)\)", src, re.MULTILINE)
    assert listed, "could not find the PHASES=(...) declaration in local-ci.sh"
    phases = set(listed.group(1).split())

    missing = sorted(set(REQUIRED_PHASES) - phases)
    assert not missing, (
        "local-ci.sh no longer runs phase(s): "
        + ", ".join(f"{p} ({REQUIRED_PHASES[p]})" for p in missing)
    )


def test_every_phase_has_a_function_to_run():
    """A phase named in PHASES with no phase_* function exits 127 at runtime."""
    src = LOCAL_CI.read_text(encoding="utf-8")
    for phase in REQUIRED_PHASES:
        fn = "phase_" + phase.replace("-", "_")
        assert re.search(rf"^{fn}\(\)", src, re.MULTILINE), (
            f"local-ci.sh declares phase '{phase}' but defines no {fn}()"
        )


def test_secrets_phase_scans_the_tracked_tree_not_the_working_directory():
    """The exact mistake this replaced: `gitleaks dir .` on a developer machine.

    A GitHub runner only has the checkout, so `dir .` was right there. Locally it
    also walks gitignored tenant data (.env.local, credentials/, config/local/,
    logs/, infra/gcp/Pulumi.<stack>.yaml) and reported 85 hits on a tree with none in
    any tracked file. Scanning `git archive HEAD` is what CI actually saw.
    """
    src = LOCAL_CI.read_text(encoding="utf-8")
    assert "git archive HEAD" in src, (
        "the secrets phase must scan `git archive HEAD` — scanning the working "
        "directory flags gitignored tenant data that can never be committed"
    )
    assert "--redact" in src, "gitleaks must keep any hit out of the terminal/log"
    assert "--exit-code 1" in src, "gitleaks must fail the phase on a finding"


def test_hooks_and_installer_are_present_and_executable():
    for hook in ("pre-commit", "pre-push"):
        path = HOOKS / hook
        assert path.is_file(), f"scripts/git-hooks/{hook} is missing"
        assert os.access(path, os.X_OK), f"scripts/git-hooks/{hook} is not executable"
    assert INSTALLER.is_file(), "scripts/install-git-hooks.sh is missing"


@pytest.mark.parametrize("hook,expected", [("pre-commit", "--fast"), ("pre-push", None)])
def test_hooks_call_local_ci(hook, expected):
    src = (HOOKS / hook).read_text(encoding="utf-8")
    assert "local-ci.sh" in src, f"{hook} does not invoke scripts/local-ci.sh"
    if expected:
        assert expected in src, f"{hook} should run the fast subset ({expected})"


def test_pre_push_skips_when_nothing_is_being_pushed():
    """Deleting a branch pushes no code, so there is nothing to validate.

    Measured while cleaning up five merged branches (2026-09-24): every
    `git push origin --delete <branch>` ran all eight phases for nothing, ~25s
    each. git reports each ref on stdin as
    `<local ref> <local sha> <remote ref> <remote sha>`, and an all-zero LOCAL
    sha means that ref is being DELETED. This executes the hook to prove it.
    """
    zero = "0" * 40
    res = subprocess.run(
        ["bash", str(HOOKS / "pre-push")],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
        input=f"refs/heads/dead {zero} refs/heads/dead 1234567890abcdef1234\n",
    )
    assert res.returncode == 0, f"pre-push failed on a deletion: {res.stderr}"
    assert "no commits to push" in res.stdout, (
        f"pre-push did not report the deletion skip; stdout={res.stdout!r}"
    )
    assert "LOCAL CI SUMMARY" not in res.stdout, (
        "pre-push ran the whole CI for a branch deletion"
    )


def test_pre_push_still_runs_the_ci_for_real_commits():
    """The deletion guard must not become a way for real pushes to skip CI."""
    src = (HOOKS / "pre-push").read_text(encoding="utf-8")
    assert "exec bash" in src and "local-ci.sh" in src, (
        "pre-push no longer runs the CI at all"
    )
    assert src.index("exec bash") > src.index("ZERO="), (
        "the CI exec must come AFTER the deletion guard, or deletions fail it"
    )