"""azure_name() — ACR / Key Vault / Storage naming constraints.

The helper is SDK-free (``infra/azure/names.py``) so CI can run these without
the large ``pulumi-azure-native`` wheel — same rationale as joblist.py. The
old code truncated the *whole* name (``f"sipp-{tenant_id}-kv"[:24]``), which
could amputate the suffix or emit a Key Vault name ending in ``-``.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_AZURE_DIR = Path(__file__).resolve().parents[2] / "infra" / "azure"
sys.path.insert(0, str(_AZURE_DIR))

from names import azure_name  # noqa: E402

ACR_RE = re.compile(r"[a-z0-9]+")
KV_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
ST_RE = re.compile(r"[a-z0-9]+")


def test_acr_lowercases_and_strips_dashes():
    name = azure_name("sipp", "MyTenant_Corp", "acr", 50, alnum_only=True)
    assert name == "sippmytenantcorpacr"
    assert 5 <= len(name) <= 50
    assert ACR_RE.fullmatch(name)


def test_acr_short_tenant_untruncated():
    assert azure_name("sipp", "acme", "acr", 50, alnum_only=True) == "sippacmeacr"


def test_acr_long_tenant_truncates_tenant_not_suffix():
    name = azure_name("sipp", "a" * 80, "acr", 50, alnum_only=True)
    assert len(name) == 50
    assert name.endswith("acr")
    assert name.startswith("sipp")


def test_kv_lowercases_and_strips_invalid_chars():
    # '_' is not [a-z0-9-], so it is stripped, not dashified.
    assert azure_name("sipp", "MyTenant_Corp", "kv", 24) == "sipp-mytenantcorp-kv"


def test_kv_uppercase_tenant():
    assert azure_name("sipp", "ABCDEF", "kv", 24) == "sipp-abcdef-kv"


def test_kv_long_tenant_truncation_preserves_suffix():
    name = azure_name("sipp", "x" * 60, "kv", 24)
    assert len(name) == 24
    assert name.endswith("-kv")
    assert KV_RE.fullmatch(name)


def test_kv_never_ends_in_dash():
    # Truncation cuts inside a dash run and must strip the trailing dash.
    name = azure_name("sipp", ("a" * 15) + "-" + ("b" * 15), "kv", 24)
    assert not name.endswith("-")
    assert KV_RE.fullmatch(name)


def test_kv_empty_tenant():
    assert azure_name("sipp", "", "kv", 24) == "sipp-kv"


def test_storage_suffix_survives_truncation():
    # The old [:24] slice amputated the "st" suffix for long tenants.
    name = azure_name("sipp", "y" * 40, "st", 24, alnum_only=True)
    assert len(name) == 24
    assert name.endswith("st")
    assert ST_RE.fullmatch(name)


def test_storage_dashes_removed():
    assert azure_name("sipp", "my-tenant", "st", 24, alnum_only=True) == "sippmytenantst"
