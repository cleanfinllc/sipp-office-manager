"""Regenerate the sanitized golden case render.

Run from the repo root::

    python tests/fixtures/om_case/regenerate.py

The fakes live in ``tests/unit/test_case_file.py`` and contain no tenant data,
so the output is safe to track. A diff here is a change to the agent's prompt
surface and deserves review in the PR.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tests.unit.test_case_file import golden_render  # noqa: E402

OUT = Path(__file__).resolve().parent / "expected_render.txt"


def main() -> None:
    OUT.write_text(golden_render() + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(OUT.read_text(encoding='utf-8'))} chars)")


if __name__ == "__main__":
    main()
