"""Guard: every credential file lives ONLY in credentials/ (canonical), and
no code references the old per-module duplicate locations.

Added 2026-06-12 after a fresh QBO re-auth (written to modules/ar-checker/)
was masked by a stale duplicate in credentials/ — multi-location credential
resolution means rotating tokens silently diverge.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CRED_PATTERNS = ("qbo-creds.json", "credentials.json", "ae-credentials.json",
                 "sunwest-creds.json", "incorp-creds.json")
EXCLUDE_DIRS = {".git", "node_modules", "__pycache__", "credentials", ".venv", "venv"}
FORBIDDEN_CODE_REFS = (
    "modules/ar-checker/qbo-creds.json",
    "modules/om-manager/qbo-creds.json",
    'PROJECT_DIR / "qbo-creds.json"',
    'SCRIPTS_DIR / "credentials.json"',
    'Path(__file__).parent / "credentials.json"',
)


def _walk(root: Path):
    for p in root.rglob("*"):
        if any(part in EXCLUDE_DIRS for part in p.parts):
            continue
        yield p


def test_no_credential_files_outside_canonical_dir():
    strays = [str(p.relative_to(ROOT)) for p in _walk(ROOT)
              if p.is_file() and p.name in CRED_PATTERNS]
    assert not strays, f"credential files outside credentials/: {strays}"


def test_no_code_references_to_duplicate_locations():
    """Scans shell as well as Python.

    Until 2026-08-17 this scanned ``.py`` only, so ``scripts/cloud-entrypoint.sh``
    — which *wrote* two of the very paths in FORBIDDEN_CODE_REFS on every
    container start, and did NOT write the canonical one — was invisible to
    the guard whose whole purpose is to catch that. om_weekly's QBO cost fetch
    failed in every cloud run for two months behind an rc=0. Provisioning code
    is code; a credential written to a non-canonical path is the same defect
    as one read from it.
    """
    offenders = []
    for p in _walk(ROOT):
        if p.suffix not in (".py", ".sh") or p.name == Path(__file__).name:
            continue
        try:
            src = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for ref in FORBIDDEN_CODE_REFS:
            if ref in src:
                offenders.append(f"{p.relative_to(ROOT)}: {ref}")
    assert not offenders, "non-canonical credential refs:\n" + "\n".join(offenders)
