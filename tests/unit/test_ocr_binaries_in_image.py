"""The OCR leg has three parts in three files, and none of them fails loudly.

``file_renamer`` reaches Tesseract through ``pytesseract`` and poppler through
``pdf2image``. Both are thin wrappers that SHELL OUT: the wheels import
perfectly on an image carrying neither binary, so a missing apt package is
invisible until the first scanned PDF, mid-run, inside a Cloud Run job.

The script makes that worse by design — the imports sit in a
``try/except ImportError`` that sets ``HAS_OCR = False`` for graceful
degradation. That guard catches a missing *package*; it cannot catch a missing
*binary*, because the import succeeds. So an image with pytesseract and no
tesseract reports ``HAS_OCR = True`` and raises ``TesseractNotFoundError`` at
call time.

The invariant, derived rather than listed:

    if office-config marks file_renamer cloud_run: true, then for every pip
    package in requirements.txt that wraps a system binary, the Dockerfile
    stage the Cloud Run job image is built from must install that binary.

Same shape as tests/unit/test_entrypoint_provisions_canonical_paths.py: three
files nobody edits together, checked mechanically instead of by eye.

Added 2026-09-09 with the cloud_run flip. file_renamer had been cloud_run:
false since it scanned ``J:\\Invoices\\Inbox`` on Windows; the 2026-07-25 Drive
migration removed its last local dependency and the flag outlived the reason,
so the image had never needed these binaries.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from core.config_loader import get_config

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
REQUIREMENTS = ROOT / "requirements.txt"

# pip package -> (apt package that provides the binary, the binary it calls)
_WRAPPERS = {
    "pytesseract": ("tesseract-ocr", "tesseract"),
    "pdf2image":   ("poppler-utils", "pdftoppm"),
}

# The Dockerfile stage Cloud Run Jobs are built from. local-scheduler and
# local-dashboard are `FROM agents`, so covering this one covers every image
# that ever executes an agent; the cloud `dashboard` service only TRIGGERS
# jobs and is deliberately excluded.
_AGENT_STAGE = "agents"


def _stages() -> dict[str, list[str]]:
    """Split the Dockerfile into {stage_name: lines}, following FROM <base>.

    A stage inherits its parent's lines so an install in `base` counts for
    `agents` — placing it higher up is correct, just not what we do today.
    """
    stages: dict[str, list[str]] = {}
    parents: dict[str, str] = {}
    current = None
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*FROM\s+(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if m:
            base, name = m.group(1), m.group(2)
            current = name or base
            stages.setdefault(current, [])
            parents[current] = re.sub(r"\$\{[^}]+\}", "", base)
            continue
        if current:
            stages[current].append(line)

    def inherited(name: str, seen: set[str] | None = None) -> list[str]:
        seen = seen or set()
        if name in seen or name not in stages:
            return []
        seen.add(name)
        return inherited(parents.get(name, ""), seen) + stages[name]

    return {name: inherited(name) for name in stages}


def _requirement_present(pkg: str) -> bool:
    """True when `pkg` is an ACTIVE requirement, not a commented-out one.

    pytesseract sat commented out for exactly this reason ("needs tesseract
    binary, install in Docker"), so a scan that ignored the `#` would have
    reported the requirement satisfied while nothing installed the package.
    """
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if re.match(rf"{re.escape(pkg)}\b", line, re.I):
            return True
    return False


def test_file_renamer_is_cloud_eligible():
    """Guard the premise. If this flips back, the rest of the file is moot and
    should be reconsidered rather than silently passing on a vacuous truth."""
    agent = (get_config("office-config") or {}).get("agents", {}).get("file_renamer")
    assert agent is not None, "file_renamer missing from office-config.json"
    assert agent.get("cloud_run") is True, (
        "file_renamer is no longer cloud_run: true — if that is deliberate, this "
        "file's invariant no longer applies and should be revisited, not deleted"
    )


@pytest.mark.parametrize("pkg,apt_pkg,binary", [
    (p, a, b) for p, (a, b) in sorted(_WRAPPERS.items())
])
def test_binary_wrapper_has_its_apt_package(pkg, apt_pkg, binary):
    if not _requirement_present(pkg):
        pytest.skip(f"{pkg} is not an active requirement")
    lines = _stages().get(_AGENT_STAGE)
    assert lines, f"no '{_AGENT_STAGE}' stage in the Dockerfile"
    body = "\n".join(lines)
    assert re.search(rf"^\s*{re.escape(apt_pkg)}\s*\\?\s*$", body, re.M) or \
        re.search(rf"\b{re.escape(apt_pkg)}\b", body), (
            f"requirements.txt installs {pkg}, which shells out to `{binary}`, but "
            f"the Dockerfile '{_AGENT_STAGE}' stage never installs {apt_pkg}. The "
            f"wheel imports fine without it and fails at the first call instead."
        )


def test_ocr_wrappers_are_actually_required():
    """The mirror image: the binaries are dead weight if nothing imports them.

    Checks the consumer, not just the manifest — an apt install kept for a
    package that was later dropped is the same class of defect as the missing
    install, and reads as working wiring.
    """
    script = (ROOT / "modules/file-renamer/rename-workflow.py").read_text(encoding="utf-8")
    for pkg in _WRAPPERS:
        if _requirement_present(pkg):
            assert re.search(rf"\b(?:import|from)\s+{re.escape(pkg)}\b", script), (
                f"{pkg} is installed and its apt package carried in the image, but "
                f"rename-workflow.py no longer imports it"
            )


def test_tesseract_language_data_is_explicit():
    """`tesseract-ocr-eng` is a transitive dependency today, but tesseract exits
    1 with "Failed loading language 'eng'" if it is ever dropped — a failure that
    names a language, not a package. Name it so the image does not depend on
    Debian keeping the recommendation."""
    if not _requirement_present("pytesseract"):
        pytest.skip("pytesseract is not an active requirement")
    body = "\n".join(_stages().get(_AGENT_STAGE, []))
    assert "tesseract-ocr-eng" in body, "language data not named explicitly"
