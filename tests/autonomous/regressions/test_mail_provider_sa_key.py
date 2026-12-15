"""Regression: mail providers must not fail with a missing SA key in infra-check.

Confirmed 2026-08-16 by the autonomous production dry loop (finding F-1,
session 20260816T1741Z): infra-check shows Critical Failure with all four mail
providers failing `Delegated Gmail auth failed for '<purpose>':
gmail_auth=service_account but no service-account key found` — the deployed
image lacks `/app/credentials/sipp-runner-key.json` (or GMAIL_SA_KEY_FILE is
unset). Gemini and all Cloud SQL checks pass; only the mail leg is down, which
keeps six agents failing and produced run failures #1169/#1171.

RED against the current deployment (expected); goes green once the deployment
fixes the key. Derives nothing from tenant literals.
"""
from __future__ import annotations

import pytest
import requests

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


def test_infra_check_reports_no_missing_gmail_sa_key(dash_url, auth_headers):
    """No Email-category gmail_* check may fail on the missing-key symptom.

    The /api/infra-check payload rows are {category, check_name, status,
    error_msg, ...}; the Email category carries gmail_ap/gmail_ar/
    gmail_invoicing/gmail_om. RED against the current deployment (measured:
    all four fail with 'Delegated Gmail auth failed ... no service-account
    key found'); green once the deployment provides the key.
    """
    r = requests.get(
        f"{dash_url}/api/infra-check",
        headers=auth_headers, timeout=120,
    )
    assert r.status_code == 200, f"/api/infra-check returned {r.status_code}"
    data = r.json()
    rows = data if isinstance(data, list) else data.get("checks", [])
    assert rows, f"unexpected infra-check payload shape: {str(data)[:200]}"
    offenders = [
        row for row in rows
        if str(row.get("category", "")).lower() == "email"
        and str(row.get("check_name", "")).startswith("gmail_")
        and str(row.get("status", "")).lower() == "fail"
        and "no service-account key found" in str(row.get("error_msg", ""))
    ]
    assert not offenders, (
        "mail providers failing on missing SA key (deployment defect F-1): "
        f"{[o.get('check_name') for o in offenders]}"
    )

