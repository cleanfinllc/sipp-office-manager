"""No test calls `asyncio.run()` directly — it fails once pytest-playwright runs.

pytest-playwright keeps an event loop running in the main thread for the rest
of the session after the first browser test, and `tests/e2e/` collects before
`tests/unit/`. A bare `asyncio.run()` then raises "cannot be called from a
running event loop": on 2026-11-30 ~27 tests passed alone and failed in a
whole-suite `pytest tests/`. Use `tests.support.aio.run_coro`.

The scan reads code only (comments and string literals are tokenized away), so
the docstrings that explain the hazard do not trip it.
"""
from __future__ import annotations

import io
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"

# path (relative to repo root) -> why a bare asyncio.run is acceptable there
ALLOWED = {
    # Pulumi's mock runtime is driven by asyncio.run on the calling thread;
    # moving it to a worker thread is unverified on a host without
    # pulumi_aws / pulumi_azure_native (both files skip there). Convert them
    # when they can be run.
    "tests/unit/test_aws_program_mocks.py": "pulumi mocks — unverified off-thread",
    "tests/unit/test_azure_program_mocks.py": "pulumi mocks — unverified off-thread",
}


def _bare_asyncio_run_lines(path: Path) -> list[int]:
    toks = list(tokenize.generate_tokens(io.StringIO(path.read_text()).readline))
    code = [t for t in toks if t.type in (tokenize.NAME, tokenize.OP)]
    hits = []
    for a, dot, b, paren in zip(code, code[1:], code[2:], code[3:]):
        if (a.string, dot.string, b.string, paren.string) == ("asyncio", ".", "run", "("):
            hits.append(a.start[0])
    return hits


def _test_files():
    for p in sorted(TESTS.rglob("*.py")):
        if "node_modules" in p.parts or "__pycache__" in p.parts:
            continue
        yield p


def test_no_bare_asyncio_run_outside_the_allow_list():
    offenders = []
    for p in _test_files():
        rel = p.relative_to(ROOT).as_posix()
        if rel in ALLOWED:
            continue
        for line in _bare_asyncio_run_lines(p):
            offenders.append(f"{rel}:{line}")
    assert not offenders, (
        "bare asyncio.run() in tests fails after pytest-playwright starts its "
        "loop; use tests.support.aio.run_coro:\n  " + "\n  ".join(offenders)
    )


def test_allow_list_entries_still_need_it():
    stale = [rel for rel in ALLOWED
             if not (ROOT / rel).exists() or not _bare_asyncio_run_lines(ROOT / rel)]
    assert not stale, f"remove from ALLOWED (no bare asyncio.run left): {stale}"


def test_detector_sees_code_and_ignores_comments(tmp_path):
    f = tmp_path / "x.py"
    f.write_text('"""asyncio.run( in a docstring"""\n# asyncio.run(x)\n'
                 "y = asyncio . run (coro())\n")
    assert _bare_asyncio_run_lines(f) == [3]


def test_run_coro_works_inside_a_running_loop():
    from tests.support.aio import run_coro

    async def inner():
        return 42

    async def outer():
        # the exact situation pytest-playwright creates
        return run_coro(inner())

    assert run_coro(outer()) == 42
