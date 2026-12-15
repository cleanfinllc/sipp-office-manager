"""Deterministic regression for the /api/finance/dscr contract.

Gate 7/8 seeded-defect exercise (session 2026-08-18): the temporary GATE-7 SEED
renamed ``project_co`` -> ``seed_broken_co`` in this endpoint's response so the
seeded image is distinguishable from the live build. This test pins the
contract key, so any build carrying that seed fails RED.

Red-first semantics are proven deterministically here: a live RED run against
the seeded revision is impossible in the GCP-only, no-local, no-promote
configuration — ``--no-traffic`` tagged revisions are not browser/API-reachable
through IAP by design (the L2 limitation verify.py documents). So
``test_dscr_contract_rejects_seeded_shape`` feeds the seeded response shape to
the same assertion helper and proves the assertion catches it.

Expectations derive from the endpoint contract (the ``dscr_results`` row shape
the blueprint returns) — never a tenant literal.
"""
from __future__ import annotations

import pytest

from tests.capabilities import autonomous_regressions_reason

pytestmark = [
    pytest.mark.autonomous,
    pytest.mark.skipif(
        bool(autonomous_regressions_reason()),
        reason=f"autonomous regressions: {autonomous_regressions_reason()}",
    ),
]


@pytest.fixture(scope="session")
def dash_url() -> str:
    from tests.cloud_auth import dashboard_url
    try:
        return dashboard_url()
    except (RuntimeError, FileNotFoundError, OSError) as e:
        pytest.skip(f"live GCP deployment required — {e}")


@pytest.fixture(scope="session")
def auth_headers() -> dict:
    from tests.cloud_auth import identity_token
    try:
        return {"Authorization": f"Bearer {identity_token()}"}
    except (RuntimeError, FileNotFoundError, OSError) as e:
        pytest.skip(f"gcloud identity token required — {e}")


def assert_dscr_contract(payload) -> None:
    """The contract the frontend relies on (dashboard.html loadFinDSCR).

    ``project_co`` is the row identity key dscr_results is keyed on
    (finance.py api_finance_dscr selects DISTINCT ON (project_co)) — a column
    name, not a tenant value, so this stays valid against a sanitised template.
    """
    assert isinstance(payload, list), f"/api/finance/dscr returned {type(payload)}"
    for row in payload:
        assert isinstance(row, dict), f"DSCR row is {type(row)}: {row!r}"
        assert "project_co" in row, (
            f"DSCR row missing project_co — seeded build? keys={sorted(row)}"
        )


def test_dscr_contract_live(dash_url, auth_headers):
    """The LIVE dashboard must satisfy the contract (and the seed must be gone)."""
    import requests

    r = requests.get(f"{dash_url}/api/finance/dscr", headers=auth_headers, timeout=30)
    assert r.status_code == 200, f"/api/finance/dscr returned {r.status_code}: {r.text[:200]}"
    assert_dscr_contract(r.json())


def test_dscr_contract_rejects_seeded_shape():
    """Red-first proof: the assertion catches the GATE-7 seed shape.

    This test is RED by construction against the seeded response (project_co
    renamed to seed_broken_co) — the same helper that passes on live. It is the
    deterministic stand-in for a live red run, which the no-traffic-revision
    unreachability makes impossible in this configuration.
    """
    seeded_payload = [{"seed_broken_co": "LLC-A", "dscr": 1.4}]
    with pytest.raises(AssertionError):
        assert_dscr_contract(seeded_payload)
