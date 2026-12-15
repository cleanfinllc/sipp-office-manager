"""`config/local/` must reach the container image, or production reads CHANGE_ME.

Noticed 2026-08-16 while running `deploy.py --action build`. That step syncs the
**tracked** `config/*.json` to GCS, and `cloud-entrypoint.sh` downloads them into
`/app/config/` whenever `GCS_BUCKET` is set. The tracked files are the sanitized
templates: `config/tenant.json` in the bucket currently carries 9 `CHANGE_ME`
placeholders.

That is inert **only** because `config/local/` is baked into the image and
`config_loader` resolves it ahead of `config/`. The safety rests entirely on
that one fact, and nothing stated it. Adding `config/local` to `.dockerignore`
is an obviously sensible hygiene change — gitignored secrets should not enter a
build context — and it would silently drop production to placeholder config:
`CHANGE_ME` company name, project id and domain, with no error anywhere.

This is the same failure mode CLAUDE.md already documents for direct
`config/`-path reads, one layer down: the placeholder is not missing data, it is
*wrong* data that loads successfully.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERIGNORE = ROOT / ".dockerignore"
ENTRYPOINT = ROOT / "scripts" / "cloud-entrypoint.sh"




def test_dockerignore_does_not_exclude_config_local():
    """The local-first config tier must be present in the build context.

    Judged with Docker's own matching (``core.build_context``), not by the
    shape of a pattern: since 2026-11-12 ``.dockerignore`` excludes secret
    FILES under ``config/local/`` (``**/*.csv``, ``plaid-config.json``, ...)
    while the tenant config must still ship. A regex over pattern text could
    not tell those apart; asking whether each real config file ships can.
    """
    from core.build_context import is_excluded, parse_dockerignore, secret_findings

    rules = parse_dockerignore(DOCKERIGNORE.read_text(encoding="utf-8"))
    representative = ["config/local/tenant.json", "config/local/entities.json",
                      "config/local/sites.json", "config/local/vendors.json",
                      "config/local/office-config.json",
                      "config/local/modules/om-manager/om-config.json"]
    local = ROOT / "config" / "local"
    real = []
    if local.is_dir():
        real = [p.relative_to(ROOT).as_posix() for p in local.rglob("*.json")
                if "statement-migration" not in p.parts
                and not secret_findings(ROOT, [p.relative_to(ROOT).as_posix()])]
    offenders = [rel for rel in representative + real if is_excluded(rel, rules)]
    assert not offenders, (
        "`.dockerignore` excludes tenant config the cloud reads: "
        f"{offenders}\n"
        "The image would then carry only the sanitized templates, and "
        "cloud-entrypoint.sh's GCS sync overwrites /app/config with the tracked "
        "placeholders — production would silently resolve CHANGE_ME values. "
        "Exclude secret FILES by name (**/ patterns), never the directory."
    )


def test_config_local_actually_exists_to_be_copied():
    """A deployment without a local tier is a template deployment.

    Not a hard failure — a fresh open-source clone legitimately has none — but
    if it exists it must not be excluded, which is what the test above pins.
    """
    local = ROOT / "config" / "local"
    if not local.is_dir():
        import pytest
        pytest.skip("no config/local tier in this checkout (template deployment)")
    assert any(local.glob("*.json")), "config/local exists but holds no configs"


def test_entrypoint_gcs_sync_is_gated_on_a_bucket():
    """The overwrite only happens under GCS_BUCKET — keep that gate explicit."""
    src = ENTRYPOINT.read_text(encoding="utf-8")
    assert "GCS_BUCKET" in src, "entrypoint no longer gates the config sync"
    idx = src.find("Downloading config files")
    assert idx != -1, "the config-download step moved; re-check this guard"
    preceding = src[max(0, idx - 400):idx]
    assert "GCS_BUCKET" in preceding, (
        "the config download is no longer guarded by GCS_BUCKET — it would run "
        "unconditionally and overwrite /app/config with tracked placeholders"
    )
