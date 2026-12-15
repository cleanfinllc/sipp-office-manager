"""Build provenance — which source a running process was built from.

The dashboard and scheduler bake code into their images (only ``modules/`` and
``config/`` are bind-mounted), so a container left running across a fix keeps
serving the OLD code and its failures look like live bugs. Curtailment run #902
died on a UniqueViolation three minutes after the ON CONFLICT fix was committed:
the fix was in the repo, the image predated it, and nothing in the failure said
so.

``/app/build-info.json`` is written at image build (see the Dockerfile ARGs, fed
from .env by scripts/local-deploy.sh). Comparing it to the working tree's HEAD
turns "mysterious stale failure" into a one-line diagnosis.
"""
from __future__ import annotations

import json
import subprocess
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_INFO_FILE = ROOT / "build-info.json"

UNKNOWN = "unknown"


@lru_cache(maxsize=1)
def image_build_info() -> dict:
    """What the running image was built from. Empty-ish dict when unknown."""
    try:
        data = json.loads(BUILD_INFO_FILE.read_text())
    except Exception:
        return {"git_sha": UNKNOWN, "git_dirty": UNKNOWN, "build_time": UNKNOWN}
    return {
        "git_sha": str(data.get("git_sha") or UNKNOWN),
        "git_dirty": str(data.get("git_dirty") or UNKNOWN),
        "build_time": str(data.get("build_time") or UNKNOWN),
    }


def working_tree_sha() -> str:
    """HEAD of the source tree this process can see, or 'unknown'.

    Inside a container there is no .git, so this returns unknown — which is
    exactly right: a container cannot judge its own staleness, only a caller on
    the host can. The host-side check lives in scripts/local-deploy.sh.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() or UNKNOWN
    except Exception:
        return UNKNOWN


def code_version() -> str:
    """Compact provenance string for recording against a run."""
    info = image_build_info()
    sha = info["git_sha"]
    if sha == UNKNOWN:
        return UNKNOWN
    suffix = "-dirty" if info["git_dirty"] == "true" else ""
    return f"{sha}{suffix}@{info['build_time']}"


def staleness() -> dict:
    """Compare the image's source to the working tree. For /health and tooling.

    ``stale`` is True/False only when both SHAs are known, and **None when it
    cannot be determined**. It used to return False in that case, which is the
    precise failure this whole codebase keeps producing: "I could not check"
    rendered as "everything is fine". Inside a container there is no .git, so
    working_tree_sha is always unknown — meaning the in-container flag reported
    a confident False while the image was genuinely six commits behind. Only a
    host-side caller (scripts/local-deploy.sh) can answer this.
    """
    info = image_build_info()
    head = working_tree_sha()
    known = info["git_sha"] != UNKNOWN and head != UNKNOWN
    return {
        "image_git_sha": info["git_sha"],
        "image_build_time": info["build_time"],
        "image_git_dirty": info["git_dirty"],
        "working_tree_sha": head,
        "comparable": known,
        "stale": (info["git_sha"] != head) if known else None,
        "stale_note": (None if known else
                       "cannot compare from here — no working tree visible. "
                       "Run scripts/local-deploy.sh start on the host, which "
                       "compares the image SHA to HEAD and rebuilds."),
    }
