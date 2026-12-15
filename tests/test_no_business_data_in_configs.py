"""Ensure no git-tracked config files contain real tenant data.

This test validates that tracked config files only contain CHANGE_ME
placeholders, not real business data. Real data must live in
config/local/ (which is gitignored).
"""
import json
from pathlib import Path

CONFIG_DIR = Path(__file__).parent.parent / "config"


def _this_tenant() -> list[str]:
    """This deployment's own identity, read from ``config/local`` — never typed
    here. A literal list would itself publish the names it guards (this file
    once spelled out the tenant's id, its admin's address and a rotated Plaid
    secret). Empty on a clean clone, where there is nothing to protect."""
    out: set[str] = set()
    for name, keys in (("tenant.json", ("tenant_id", "company_name", "company_short",
                                         "oauth_allowed_domain", "admin_email",
                                         "gcp_project_id", "gmail_delegated_user",
                                         "gcp_deploy_account")),
                       ("company-profile.json", ("company_name", "admin_email"))):
        try:
            data = json.loads((CONFIG_DIR / "local" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for key in keys:
            value = str(data.get(key) or "").strip()
            if len(value) >= 3 and "CHANGE_ME" not in value:
                out.update({value, value.lower(), value.upper(), value.capitalize()})
                if "@" in value:
                    out.add(value.split("@", 1)[0])
    return sorted(out)

# Values that should never appear in git-tracked config files
BLOCKED_PATTERNS = [
    "examplecap",
    "contoso",
    "Fairhaven",
    "Riverton",
    "Maplewood",
    "Pine Hollow",
    "Bayport Harbor",
    "Crestline Harborview",
    "Lakeside CC Solar",
    "EX 1 Solar",
    "Meridian Health",
    "access-production-",
    *_this_tenant(),
]


def test_no_business_data_in_tracked_configs():
    """Tracked config/*.json files must not contain real tenant data."""
    for f in sorted(CONFIG_DIR.glob("*.json")):
        # Skip config/local/ directory
        if "local" in f.parts:
            continue
        content = f.read_text(encoding="utf-8")
        for pattern in BLOCKED_PATTERNS:
            assert pattern not in content, (
                f"Found blocked pattern '{pattern}' in tracked config file: {f}. "
                f"Move real data to config/local/{f.name} and replace with CHANGE_ME."
            )


def test_no_business_data_in_tracked_config_examples():
    """Tracked config/examples/*.json files must not contain real tenant data."""
    examples_dir = CONFIG_DIR / "examples"
    if not examples_dir.exists():
        return
    for f in sorted(examples_dir.glob("*.json")):
        content = f.read_text(encoding="utf-8")
        for pattern in BLOCKED_PATTERNS:
            assert pattern not in content, (
                f"Found blocked pattern '{pattern}' in tracked example file: {f}. "
                f"Replace with CHANGE_ME or generic placeholder."
            )


def _iter_scalars(obj, path=""):
    """Yield (json_path, value) for every scalar in a nested structure."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_scalars(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _iter_scalars(v, f"{path}[{i}]")
    else:
        yield path, obj


# Keys whose value identifies a specific tenant's external resource. A literal
# denylist cannot catch these — the values are opaque random tokens — so match
# structurally instead. This is the rule that would have caught the real Google
# Drive folder ID sitting in the tracked config/storage.json (found 2026-07-30):
# `gdrive_base_folder` was correctly "CHANGE_ME" while
# `gdrive_base_folder_id` held the live ID, which also silently masked a
# config-resolution bug because the ID takes precedence over the folder name.
_ID_KEY_SUFFIXES = (
    "_folder_id", "_client_id", "_project_id", "_account_id", "_tenant_id",
    "_bucket", "_dataset", "_subscription_id", "_workspace_id",
)
_PLACEHOLDERS = {"", "CHANGE_ME", "your-gcp-project-id", "changeme", "TODO"}


def _looks_opaque(value: str) -> bool:
    """True for random-looking external resource identifiers."""
    if len(value) < 15:
        return False
    has_alpha = any(c.isalpha() for c in value)
    has_digit = any(c.isdigit() for c in value)
    # Reject human-readable strings: real prose has spaces.
    return has_alpha and has_digit and " " not in value


def test_no_opaque_resource_ids_in_tracked_configs():
    """Tracked configs must not carry live external resource identifiers.

    Real IDs belong in config/local/. They are credentials-adjacent: a Drive
    folder ID or GCP project ID names a specific tenant's resource even though
    it is not itself a secret.
    """
    import json

    roots = [CONFIG_DIR, CONFIG_DIR / "examples"]
    offenders = []
    for root in roots:
        if not root.exists():
            continue
        for f in sorted(root.glob("*.json")):
            if "local" in f.parts:
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            for path, value in _iter_scalars(data):
                if not isinstance(value, str) or value in _PLACEHOLDERS:
                    continue
                key = path.rsplit("/", 1)[-1].split("[")[0]
                if key.startswith("_"):        # *_note fields are documentation
                    continue
                if key.endswith(_ID_KEY_SUFFIXES) and _looks_opaque(value):
                    offenders.append(f"{f.relative_to(CONFIG_DIR.parent)}:{path} = {value}")

    assert not offenders, (
        "Live external resource IDs in tracked config files:\n  "
        + "\n  ".join(offenders)
        + "\nMove each to config/local/<same-name>.json and blank it here."
    )


# Tenant identity in EMAIL/DOMAIN form. Deliberately narrower than
# BLOCKED_PATTERNS: bare tokens like "Fairhaven" legitimately appear in
# incident write-ups and test fixtures, but an address or a mail domain never
# belongs in tracked source. Anchored so the public repo URL
# (github.com/contosollc/...) does not match.
TENANT_IDENTITY_PATTERNS = [
    "examplecap.example",
    "@contoso",
    *(t for t in _this_tenant() if "@" in t or "." in t),
]

# The only files allowed to contain them are the detectors themselves — they
# cannot do their job without spelling out what they detect.
_DETECTOR_FILES = {
    ".gitleaks.toml",
    "tests/test_no_business_data_in_configs.py",
}


def test_no_tenant_identity_in_any_tracked_file():
    """No tracked file may hardcode a tenant email address or mail domain.

    The config-only guards above did not cover Python source, which is how
    `mcp_servers/sipp_gdrive_server.py` shipped a delegated-subject address in
    its module docstring (found 2026-08-08). CLAUDE.md's first hard rule is that
    company names, emails, project IDs and domains are never hardcoded — this
    extends enforcement to every tracked file, not just `config/*.json`.
    """
    import subprocess

    root = Path(__file__).parent.parent
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        capture_output=True, text=True, cwd=root, check=True,
    ).stdout.split("\0")

    offenders = []
    for rel in tracked:
        if not rel or rel in _DETECTOR_FILES:
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, ValueError):
            continue          # binary (e.g. the .docx questionnaire)
        for pattern in TENANT_IDENTITY_PATTERNS:
            if pattern in content:
                line = next(
                    (i for i, ln in enumerate(content.splitlines(), 1)
                     if pattern in ln), 0)
                offenders.append(f"{rel}:{line} contains '{pattern}'")

    assert not offenders, (
        "Tenant email/domain hardcoded in tracked files:\n  "
        + "\n  ".join(offenders)
        + "\nRead it from config (tenant.json / company-profile.json) or refer "
          "to it generically. Never write a real address into source or docs."
    )


def test_config_local_not_tracked():
    """config/local/ must be gitignored (not tracked)."""
    import subprocess
    result = subprocess.run(
        ["git", "ls-files", "config/local/"],
        capture_output=True, text=True, cwd=Path(__file__).parent.parent
    )
    tracked = result.stdout.strip()
    assert not tracked, (
        f"config/local/ files are tracked in git! Untrack them:\n{tracked}"
    )

# ── local must agree with CI ────────────────────────────────────────────────


def test_gitleaks_rules_find_nothing_in_tracked_files():
    """Whatever `.gitleaks.toml` would flag in CI must fail HERE too.

    `TENANT_IDENTITY_PATTERNS` above is deliberately narrower than the gitleaks
    denylist — bare tokens like a tenant id legitimately appear in incident
    write-ups. That reasoning is sound, and it also opened a gap: gitleaks
    additionally matches a tenant-name-plus-`office` regex, which catches a GCP
    PROJECT ID. So `docs/internal/CLOUD_SQL_MIGRATION_PLAN.md` shipped
    `gcloud config set project example-office-manager`, this suite stayed green,
    and CI's secret-scan went red on `main` for two merges before anyone
    looked (2026-08-12).

    A local guard that is quieter than the CI guard trains you to trust the
    local one. This test closes that by applying the SAME regexes to the same
    files, honouring the same allowlist — so a red CI is always reproducible
    with `pytest`.
    """
    import re
    import subprocess

    root = Path(__file__).parent.parent
    toml = (root / ".gitleaks.toml").read_text(encoding="utf-8")

    # Rule regexes: `regex = '''...'''` blocks.
    rules = re.findall(r"regex\s*=\s*'''(.*?)'''", toml, re.S)
    assert rules, "no rules parsed from .gitleaks.toml — this test would be vacuous"

    # Allowlisted path regexes.
    allow_block = toml.partition("[allowlist]")[2]
    allow = re.findall(r"'''(.*?)'''", allow_block, re.S)

    tracked = subprocess.run(["git", "ls-files"], cwd=root,
                             capture_output=True, text=True).stdout.split()
    assert tracked, "git ls-files returned nothing"

    compiled = [re.compile(r) for r in rules]
    allowed = [re.compile(a) for a in allow]

    offenders: list[str] = []
    for rel in tracked:
        # gitleaks skips its own config; so must we — a detector file cannot do
        # its job without spelling out what it detects. Same reasoning as
        # _DETECTOR_FILES above.
        if rel in _DETECTOR_FILES:
            continue
        if any(a.search(rel) for a in allowed):
            continue
        path = root / rel
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, IsADirectoryError):
            continue
        for rx in compiled:
            m = rx.search(text)
            if m:
                line = text[:m.start()].count("\n") + 1
                offenders.append(f"{rel}:{line} matches {rx.pattern[:60]}")
                break

    assert not offenders, (
        f"{len(offenders)} tracked file(s) would fail CI's gitleaks scan:\n  "
        + "\n  ".join(offenders)
        + "\n\nThese are the same rules the `secrets` phase of scripts/local-ci.sh runs."
    )
