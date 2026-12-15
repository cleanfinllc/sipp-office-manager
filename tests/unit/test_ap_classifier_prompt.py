"""The AP classifier prompt must name the real tenant, not the sanitized placeholders.

`step1_fetch._LLM_CLASSIFY_SYSTEM` was a hardcoded literal left behind by the
open-source scrub. It told Gemini our entities were "Your Company LLC" and
"Entity 1 LLC ... Entity 8 LLC", while the documents were from Fairhaven Solar
LLC, Riverton Solar LLC and the rest. The decisive rule — "is the sender one of
ours?" — could therefore never fire, so the model had nothing to apply it to and
answered inconsistently: the same POS Harborview PDF was classified "invoice" at
05:08 and "other" at 05:11, and our own outgoing AR invoices were repeatedly
booked as AP bills the company owes.

That looked like an LLM problem. It was a prompt built from placeholder config.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "modules" / "ap-checker" / "scripts"))

PLACEHOLDERS = (
    "Your Company LLC",
    "Your Company",
    "yourdomain.com",
    "Entity 1 LLC",
    "Entity 8 LLC",
    "CHANGE_ME",
)


@pytest.fixture(scope="module")
def step1():
    import step1_fetch
    return step1_fetch


def test_prompt_carries_no_placeholder_identities(step1):
    prompt = step1._classify_system_prompt()
    leaked = [p for p in PLACEHOLDERS if p in prompt]
    assert not leaked, (
        f"classifier prompt still names sanitized placeholders {leaked} — Gemini "
        "cannot match them against real documents and will guess"
    )


def test_prompt_names_the_resolved_tenant(step1):
    """Derived from the resolver, never hardcoded — valid for any tenant."""
    parent, domain, entities = step1._our_entities()
    prompt = step1._classify_system_prompt()

    assert parent, "no parent company resolved from company-profile/tenant config"
    assert parent in prompt, f"parent company {parent!r} missing from the prompt"
    if domain:
        assert domain in prompt, f"sender domain {domain!r} missing from the prompt"


def test_prompt_lists_every_portfolio_entity(step1):
    """A missing SPV is an AR invoice that gets booked as an AP bill."""
    _, _, entities = step1._our_entities()
    prompt = step1._classify_system_prompt()

    assert entities, "no portfolio LLCs resolved — the sender rule has nothing to match"
    missing = [e for e in entities if e not in prompt]
    assert not missing, f"portfolio entities absent from the prompt: {missing}"


def test_entities_come_from_curated_ap_config(step1):
    """ap-config's `llcs` wins over entities.json, which carries non-company rows."""
    import json
    from _common import ap_config_path

    with open(ap_config_path(), encoding="utf-8") as f:
        configured = [str(n) for n in (json.load(f).get("llcs") or [])]
    if not configured:
        pytest.skip("tenant ap-config.json has no `llcs` list")

    _, _, resolved = step1._our_entities()
    assert resolved == [n for n in configured if "CHANGE_ME" not in n]


def test_no_placeholder_identities_hardcoded_in_ap_source():
    """Guard the whole module, not just the one prompt that was caught."""
    offenders = []
    for path in (ROOT / "modules" / "ap-checker").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            # Comments and docstrings may discuss the placeholders — that is how
            # this bug is documented. Only live strings matter.
            if stripped.startswith("#") or "CHANGE_ME" in stripped and "startswith" in stripped:
                continue
            for token in ("Your Company LLC", "yourdomain.com", "Entity 1 LLC"):
                if token in line and "test" not in path.name:
                    offenders.append(f"{path.relative_to(ROOT)}:{line_no}: {stripped[:80]}")
    assert not offenders, (
        "sanitized placeholder identities hardcoded in AP source — read them from "
        "config_loader instead:\n  " + "\n  ".join(offenders)
    )


# ── AR-vs-AP must be judged by the BILLER, not the email envelope ────────────
#
# A vendor invoice forwarded into the AP mailbox arrives FROM our own domain.
# The prompt used to say "If the sender is {parent} or from a {domain} address,
# the document is OUTGOING (AR) ... NOT invoice", which fired on the envelope.
# Gemini followed it correctly and rejected a genuine Panel Polishers bill,
# stating in its own reason: "This document is an invoice from an external
# vendor, likely forwarded internally, so 'other' is appropriate."
#
# The AR protection itself must stay — outbound PPA invoices are billed BY our
# SPVs and must never be booked as AP.

def test_prompt_defines_biller_as_the_document_not_the_email(step1):
    prompt = step1._classify_system_prompt()
    assert "BILLER NAMED ON THE DOCUMENT" in prompt
    assert "It is NOT the email account the" in prompt


def test_prompt_handles_a_forwarded_vendor_invoice(step1):
    """Staff forward bills in from their own address — the standard way a human
    injects an invoice. Without this the workflow is structurally impossible."""
    prompt = step1._classify_system_prompt()
    assert "FORWARDING RULE" in prompt
    assert "does NOT make the attachment ours" in prompt


def test_ar_protection_is_still_stated(step1):
    """Relaxing the envelope rule must not open the door to our own AR."""
    parent, _, entities = step1._our_entities()
    prompt = step1._classify_system_prompt()
    assert 'NEVER as "invoice"' in prompt
    assert parent in prompt
    assert entities, "no portfolio LLCs resolved — AR protection has nothing to match"
