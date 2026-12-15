"""gcloud re-auth must use the copy/paste flow — never launch a browser.

Operator escalation 2026-08-17: on WSL2 the browser-launching
`gcloud auth login` / `gcloud auth application-default login` flows hang —
"time and again". The canonical fix has existed since before this session
(`scripts/wsl2-gcloud-auth.py`, which runs both flows with
`--no-launch-browser`), but nothing routed through it: `_ensure_gcp_auth`
launched the browser form directly, two scripts' error messages TOLD the
operator to run the browser form, and five docs documented it. Tonight it
hung a production image build mid-recovery.

The fix is unconditional, not WSL-gated: this repo's supported runtime is a
Linux shell with WSL2 as the normal case, the copy/paste flow works
everywhere, and a conditional would leave the hang one un-detected
environment away. A second guard refuses interactive re-auth entirely when
stdin is not a TTY — a backgrounded pipeline must fail loudly with
instructions, not sit forever waiting on a paste prompt nobody can see.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import deploy  # noqa: E402


def test_user_login_cmd_never_launches_a_browser():
    cmd = deploy._gcloud_login_cmd("user")
    assert cmd[:3] == ["gcloud", "auth", "login"]
    assert "--no-launch-browser" in cmd


def test_adc_login_cmd_never_launches_a_browser():
    cmd = deploy._gcloud_login_cmd("adc")
    assert cmd[:4] == ["gcloud", "auth", "application-default", "login"]
    assert "--no-launch-browser" in cmd


def test_account_is_threaded_through():
    cmd = deploy._gcloud_login_cmd("user", account="ops@example.com")
    assert "ops@example.com" in cmd
    assert "--no-launch-browser" in cmd


def test_non_tty_reauth_refuses_with_instructions(monkeypatch):
    """A backgrounded build must not hang on a paste prompt nobody can see."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit):
        deploy._refuse_reauth_without_tty()


def test_non_tty_refusal_names_the_canonical_helper(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit):
        deploy._refuse_reauth_without_tty()
    assert "wsl2-gcloud-auth" in capsys.readouterr().err, (
        "the refusal must point at scripts/wsl2-gcloud-auth.py — an error "
        "that names no remedy sends the operator back to the browser flow"
    )


def test_tty_reauth_proceeds(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    deploy._refuse_reauth_without_tty()   # must not raise


def test_deploy_has_no_bare_browser_launching_auth():
    """No CALL SITE may bypass the helper — the two 2026-08-17 offenders ran
    the literal lists directly. The literals legitimately appear once each
    inside `_gcloud_login_cmd`, which is the place that appends the flag."""
    src = (ROOT / "deploy.py").read_text(encoding="utf-8")
    assert 'subprocess.run(["gcloud", "auth", "login"]' not in src
    assert 'subprocess.run(["gcloud", "auth", "application-default", "login"]' not in src
    # And the helper itself must be what the re-auth path runs.
    import inspect
    ensure_src = inspect.getsource(deploy._ensure_gcp_auth)
    assert "_gcloud_login_cmd" in ensure_src
    assert "_refuse_reauth_without_tty" in ensure_src


def test_no_markdown_instructs_the_browser_launching_form():
    """Docs are how the bug recurs: an operator follows the written command.

    Every tracked markdown file must, wherever it shows a gcloud login
    command, EITHER carry --no-launch-browser or point at
    scripts/wsl2-gcloud-auth.py, which supplies the flag itself.
    docs/internal/CHANGES.md is excluded — it is a historical record of what past
    versions did, not an instruction.

    The escape hatch is checked over the surrounding PARAGRAPH, not the single
    line. Prose wraps: CLAUDE.md's own Hard Rule says "Run
    `scripts/wsl2-gcloud-auth.py` which / handles both `gcloud auth login`
    and ..." across two lines. A line-scoped check flagged the very rule it
    exists to enforce (2026-08-17), and its failure message advertised a
    reference-the-script escape hatch the code never implemented — so the only
    way to satisfy it was to make the documentation worse.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "*.md"],
        capture_output=True, text=True, cwd=ROOT, check=True,
    ).stdout.split("\0")
    bare = re.compile(
        r"gcloud auth (?:application-default )?login"
        r"(?!\s+--no-launch-browser)(?!`? +--no-launch-browser)")
    # A blank line ends a paragraph; within one, either remedy counts.
    remedies = ("--no-launch-browser", "wsl2-gcloud-auth.py")
    offenders = []
    for rel in tracked:
        if not rel or rel == "docs/internal/CHANGES.md":
            continue
        path = ROOT / rel
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines, 1):
            if not bare.search(line):
                continue
            # Walk out to the paragraph boundaries around this line.
            lo = i - 1
            while lo > 0 and lines[lo - 1].strip():
                lo -= 1
            hi = i
            while hi < len(lines) and lines[hi].strip():
                hi += 1
            para = "\n".join(lines[lo:hi])
            if not any(r in para for r in remedies):
                offenders.append(f"{rel}:{i}: {line.strip()[:90]}")
    assert not offenders, (
        "markdown still instructs the browser-launching gcloud flow (hangs on "
        "WSL2):\n  " + "\n  ".join(offenders)
        + "\nIn the same paragraph, either pass `--no-launch-browser` or "
          "reference scripts/wsl2-gcloud-auth.py."
    )


def test_the_markdown_guard_still_catches_a_bare_command(tmp_path, monkeypatch):
    """The paragraph window must not become a licence to write the bare form.

    A guard widened to fix a false positive is worth nothing if it stops
    catching the true positive, so this drives the same paragraph logic over
    fixtures: a bare command fails, and each remedy on a NEIGHBOURING line
    passes.
    """
    bare = re.compile(
        r"gcloud auth (?:application-default )?login"
        r"(?!\s+--no-launch-browser)(?!`? +--no-launch-browser)")
    remedies = ("--no-launch-browser", "wsl2-gcloud-auth.py")

    def flagged(text: str) -> bool:
        lines = text.splitlines()
        for i, line in enumerate(lines, 1):
            if not bare.search(line):
                continue
            lo = i - 1
            while lo > 0 and lines[lo - 1].strip():
                lo -= 1
            hi = i
            while hi < len(lines) and lines[hi].strip():
                hi += 1
            if not any(r in "\n".join(lines[lo:hi]) for r in remedies):
                return True
        return False

    assert flagged("Re-auth with `gcloud auth login`.")
    assert flagged("Run `gcloud auth application-default login` to refresh ADC.")
    # Remedy on an adjacent line inside the same paragraph — accepted.
    assert not flagged(
        "Run `scripts/wsl2-gcloud-auth.py` which\nhandles `gcloud auth login`.")
    assert not flagged("`gcloud auth login --no-launch-browser`")
    # Remedy in a DIFFERENT paragraph does not launder the bare command.
    assert flagged(
        "Use scripts/wsl2-gcloud-auth.py normally.\n\nOtherwise run "
        "`gcloud auth login`.")
