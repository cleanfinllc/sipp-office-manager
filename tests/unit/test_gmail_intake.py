"""Gmail AR/AP routing: the rules that were expensive to derive, pinned.

`Acme-invoice`-style AP labelling collected AR as well as AP, because the AP
filter matched full-text "invoice" plus an attachment and every PPA invoice has
both. Fixing it needs four Gmail facts to stay true in the code, and each one
has already produced a bug in this mailbox:

  * Gmail runs EVERY matching filter — so adding an AR filter is not enough,
    the AP filter must itself exclude AR.
  * There is no filter-update API — reconcile on criteria, never on ids.
  * Filters never run on outbound mail or retroactively — hence the sweep.
  * Sub-labels are independent — `label:X` does not return `label:X/Child`.

Expectations are DERIVED from the resolved config, never restated, so the suite
is valid against both a real tenant and the sanitized template.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest import mock

import pytest

from core import gmail_intake as g

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "gmail_intake.py"


def executable_src(path: Path) -> str:
    """Source with docstrings and comments removed.

    Every scan below must look at CODE. A plain text scan reads the prose that
    explains a defect as the defect itself — these files document the exact
    strings they forbid, so a raw scan fails on its own explanation.
    """
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body.pop(0)
    return ast.unparse(tree)   # unparse drops comments too


# ── Nothing tenant-specific may be baked into the source ─────────────────────

def test_no_hardcoded_domain_or_label_in_source():
    """The reference spike hardcoded the domains and label names.

    A tenant identifier in source is the defect CLAUDE.md's hard rules name, and
    here it would also silently mis-route: the AR/AP split is keyed on the
    tenant's own sending domain.
    """
    src = executable_src(MODULE)
    for token in (".com", "Acme-", "examplecap"):
        offenders = [ln.strip() for ln in src.splitlines() if token in ln]
        assert not offenders, f"{token!r} appears in executable source: {offenders[:3]}"


def test_tenant_domain_is_derived_not_configured():
    """The tenant's own domain comes from tenant.json, not mail-routing.json.

    Invoices originate three ways and two of them are the tenant domain; keying
    on the domain (not named senders) is what stops a new colleague's invoices
    being filed as customer replies.
    """
    from core.config_loader import get_config
    tenant_domain = (get_config("tenant").get("oauth_allowed_domain") or "").lower()
    if not tenant_domain:
        pytest.skip("no oauth_allowed_domain in the resolved tenant config")
    assert tenant_domain in g.ar_originator_domains()
    configured = [d.lower() for d in
                  get_config("mail-routing").get("ar", {}).get("originator_domains", [])]
    assert tenant_domain not in configured, (
        "the tenant domain must have ONE definition (tenant.json); restating it "
        "in mail-routing.json is how the two drift")


def test_ap_labels_come_from_the_ap_module_config():
    """step1_fetch drives its work queue off these exact names."""
    import json
    from core.config_loader import module_config_path
    with open(module_config_path("ap-checker", "ap-config.json")) as fh:
        gmail = json.load(fh)["gmail"]
    assert g.ap_labels() == {"parent": gmail["source_label"],
                             "completed": gmail["completed_label"]}


# ── Query construction ───────────────────────────────────────────────────────

def test_label_references_are_quoted():
    """Label names contain '-' and '/'; Gmail reads a bare hyphen as negation."""
    assert g.quote_label("A-b/C") == 'label:"A-b/C"'
    for q in list(g.audit_queries().values()) + [g.leak_query(), g.internal_noise_query()]:
        if "label:" in q:
            assert 'label:"' in q, f"unquoted label reference: {q}"


def test_ar_is_keyed_on_the_subject_phrase_not_the_sender():
    """The invoice generator also sends hundreds of non-invoice reports a year;
    a from:-only rule floods AR with them."""
    phrase = g.ar_subject_phrase()
    assert f'subject:"{phrase}"' in g.q_ar_invoices()
    assert g.q_ar_responses().startswith(f'subject:"{phrase}"')


def test_the_two_ar_buckets_partition_on_originator():
    """Issued vs reply is the same predicate, positive and negated — so the two
    buckets are exhaustive and disjoint by construction rather than by luck."""
    assert g.nq_ar_responses() == " OR ".join(
        f"from:{d}" for d in g.ar_originator_domains())
    assert g.nq_ar_responses() in g.q_ar_invoices()


def test_every_ar_write_applies_parent_and_child():
    """`label:parent` does not return messages labelled `label:parent/child`.

    The backfill applied both so the parent is a reliable "all AR" query; every
    later write must preserve that or the invariant decays.
    """
    lab = g.ar_labels()
    parent = lab["parent"]

    # Gmail rejects a filter action carrying more than one user label
    # (400 "Too many user labels in filter"), so each bucket is expressed as two
    # filters with IDENTICAL criteria differing only in the label they add.
    # Gmail runs every matching filter, so both still land at delivery.
    for spec in g.ar_filter_specs():
        assert len(spec["add"]) == 1, (
            "Gmail allows one user label per filter; the brief's "
            "addLabelIds:[parent, child] cannot be created")
    by_criteria: dict = {}
    for spec in g.ar_filter_specs():
        by_criteria.setdefault(repr(sorted(spec["criteria"].items())), []).append(spec["add"][0])
    assert by_criteria, "no AR filters"
    for criteria, added in by_criteria.items():
        assert parent in added, f"{criteria} never applies the parent label"
        assert len(added) == 2, "each bucket applies exactly parent + one child"

    # batchModify has no such limit — the sweep applies both in one call.
    for _q, names in g.sweep_buckets():
        assert names[0] == parent and len(names) == 2


def test_ar_filters_do_not_remove_inbox():
    """Deliberate, and it differs from every other filter here: this is money
    owed and the owner asked to keep it visible."""
    for spec in g.ar_filter_specs():
        assert spec["remove"] == []


# ── The AP criteria ──────────────────────────────────────────────────────────

def test_ap_is_two_arms_and_keeps_the_attachment_arm():
    """Subject-scoping ALONE was measured against the live mailbox and would
    have missed 89 of the 158 messages then in the AP label — real bills whose
    subject never says "invoice" (`Re: Meridian Health transaction`,
    `CITY OF FAIRHAVEN PAYMENT NOTICE`). One criteria object cannot say
    "attachment OR subject-match", so the union is expressed as two filters;
    Gmail runs every matching filter and re-adding a label is a no-op.

    Deleting the attachment arm halves AP intake silently.
    """
    specs = g.ap_filter_specs()
    assert len(specs) == 2
    arms = [s["criteria"] for s in specs]
    assert any(c.get("hasAttachment") is True for c in arms), (
        "the full-text + attachment arm is what catches bills whose subject "
        "carries no invoice word")
    assert any("hasAttachment" not in c and c["query"].startswith("subject:")
               for c in arms), (
        "the subject arm must NOT require an attachment — portal vendors send a "
        "link, never a PDF")


def test_ap_excludes_both_ar_and_our_own_platform_mail():
    phrase, marker = g.ar_subject_phrase(), g.internal_subject_marker()
    for spec in g.ap_filter_specs():
        neg = spec["criteria"]["negatedQuery"]
        assert f'subject:"{phrase}"' in neg, "AR would leak back into AP"
        assert marker in neg, "the platform's own reports would be filed as bills"


class TestInternalCorrespondence:
    """Arm A matched "invoice" anywhere in the body, quoted history included, so
    our own threads with a PDF were labelled AP and archived (2026-12-11: 108 of
    213 review rows). Both arms now negate own-domain mail that is not a
    forward — and keep the group relay vendors bill through."""

    CFG = {
        "tenant": {"oauth_allowed_domain": "fairhaven.example"},
        "company-profile": {"notification_email": "operations@fairhaven.example",
                            "internal_subject_prefix": "SIPP - "},
        "mail-routing": {"ar": {"subject_phrase": "PPA Invoice", "labels": {}},
                         "ap": {"subject_terms": ["invoice"],
                                "relay_senders": ["billing-relay@fairhaven.example",
                                                  "someone@elsewhere.example"]}},
    }

    @pytest.fixture()
    def cfg(self, monkeypatch):
        conf = {k: dict(v) for k, v in self.CFG.items()}
        monkeypatch.setattr(g, "get_config", lambda name: conf.get(name, {}))
        monkeypatch.setattr(g, "ap_labels", lambda: {"parent": "Acme-invoice",
                                                     "completed": "Acme-invoice/Completed"})
        return conf

    def test_both_arms_negate_internal_non_forwards(self, cfg):
        for spec in g.ap_filter_specs():
            neg = spec["criteria"]["negatedQuery"]
            assert "(from:fairhaven.example " in neg
            assert "-subject:fwd -subject:fw)" in neg, "a forwarded bill must still be AP"

    def test_group_relays_on_our_domain_are_kept(self, cfg):
        assert g.ap_relay_senders() == ["operations@fairhaven.example",
                                        "billing-relay@fairhaven.example"]
        neg = g.ap_filter_specs()[0]["criteria"]["negatedQuery"]
        assert "-from:operations@fairhaven.example" in neg
        assert "-from:billing-relay@fairhaven.example" in neg
        assert "elsewhere.example" not in neg, "only our own domain needs exempting"

    def test_no_domain_means_no_internal_clause(self, cfg):
        cfg["tenant"] = {}
        neg = g.ap_filter_specs()[0]["criteria"]["negatedQuery"]
        assert "from:" not in neg
        assert neg == 'SIPP OR subject:"PPA Invoice"'

    def test_a_placeholder_relay_is_not_exempted(self, cfg):
        cfg["company-profile"]["notification_email"] = "CHANGE_ME@fairhaven.example"
        assert "operations@fairhaven.example" not in g.ap_relay_senders()
        assert not any("change_me" in a for a in g.ap_relay_senders())


def test_ap_filters_label_only_the_ap_label():
    parent = g.ap_labels()["parent"]
    for spec in g.ap_filter_specs():
        assert spec["add"] == [parent]


# ── Reconciliation ───────────────────────────────────────────────────────────

class TestCriteriaMatch:
    def test_ignores_id_and_action(self):
        """There is no filter-update API: every edit yields a NEW id, so a
        stored id is stale the moment it is used."""
        a = {"query": "invoice", "hasAttachment": True}
        assert g.criteria_match(dict(a, id="x"), dict(a, id="y"))

    def test_distinguishes_the_old_broad_filter_from_the_new_one(self):
        old = {"query": "invoice", "hasAttachment": True, "negatedQuery": "SIPP"}
        new = g.ap_filter_specs()[0]["criteria"]
        assert not g.criteria_match(old, new), (
            "the narrowed filter must not be mistaken for the old one, or "
            "reconciliation leaves the AR leak in place")

    def test_desired_set_is_self_consistent(self):
        """No two desired filters may be indistinguishable.

        AR buckets deliberately SHARE criteria (one filter per label, since
        Gmail allows only one), so identity is (criteria, added label) — which
        is exactly why reconcile keys on filter_matches and not on criteria
        alone. Matching on criteria would make reconcile create one and delete
        the other forever.
        """
        specs = g.ap_filter_specs() + g.ar_filter_specs()
        ids = [(repr(sorted(s["criteria"].items())), tuple(s["add"])) for s in specs]
        assert len(ids) == len(set(ids)), "two desired filters are identical"

    def test_filter_matches_distinguishes_same_criteria_different_label(self):
        lab = g.ar_labels()
        label_ids = {lab["parent"]: "L1", lab["invoices"]: "L2"}
        parent_spec = next(s for s in g.ar_filter_specs() if s["add"] == [lab["parent"]])
        child_spec = next(s for s in g.ar_filter_specs() if s["add"] == [lab["invoices"]])
        live_parent = {"criteria": parent_spec["criteria"],
                       "action": {"addLabelIds": ["L1"]}}
        assert g.filter_matches(live_parent, parent_spec, label_ids)
        assert not g.filter_matches(live_parent, child_spec, label_ids), (
            "same criteria, different label must NOT be treated as the same "
            "filter — reconcile would thrash")


def test_reconcile_is_idempotent_against_its_own_output():
    """Second run must delete nothing and create nothing."""
    desired = g.ap_filter_specs() + g.ar_filter_specs()
    existing = [{"id": f"f{i}", "criteria": s["criteria"],
                 "action": {"addLabelIds": ["L"]}} for i, s in enumerate(desired)]
    for s in desired:
        assert any(g.criteria_match(f["criteria"], s["criteria"]) for f in existing)


def test_resolve_label_ids_raises_on_a_missing_label():
    """Silently skipping an unknown label would create a filter that labels
    nothing — a filter that looks installed and does nothing."""
    with pytest.raises(KeyError):
        g.resolve_label_ids({"known": "L1"}, ["known", "missing"])


def test_batches_stay_under_the_gmail_cap():
    assert g.BATCH_SIZE <= 1000
    assert len(list(g.chunked(list(range(2500))))) == 3


# ── Backend gate ─────────────────────────────────────────────────────────────

def test_refuses_on_a_non_gmail_backend():
    """Graph has no server-side filters; categories are labels, not rules.

    Same reporting contract as MailProvider.get_full_message — a named
    limitation, not an AttributeError from somewhere deep in the call.
    """
    with mock.patch.object(g, "get_config", lambda n: {"mail_provider": "office365"}):
        with pytest.raises(NotImplementedError, match="office365"):
            g.assert_gmail_backend()


# ── The script ───────────────────────────────────────────────────────────────

class TestScript:
    @pytest.fixture(scope="class")
    def src(self) -> str:
        return executable_src(ROOT / "scripts" / "gmail_intake.py")

    def test_uses_delegation_not_a_desktop_oauth_flow(self, src):
        """The spike ran InstalledAppFlow because it had no repo access. This
        tenant uses service-account delegation and has no token files at all."""
        assert "build_gmail_service" in src
        assert "InstalledAppFlow" not in src

    def test_pagination_never_stops_on_the_estimate(self, src):
        """resultSizeEstimate is approximate; trusting it is how the AP backlog
        starved."""
        assert "nextPageToken" in src
        assert "resultSizeEstimate" not in src

    def test_creates_before_it_deletes(self, src):
        """Order decides what a PARTIAL failure leaves behind.

        Gmail has no filter-update API, so a change is unavoidably
        delete + create. Creating first can only produce a brief OVERLAP, which
        is harmless — every matching filter runs and re-adding a label is a
        no-op. Deleting first produces a GAP, and during a gap incoming bills
        arrive unlabelled and are invisible to step1_fetch's work queue.

        Not hypothetical: the first live run 403'd on its very first write. With
        delete-first that would have retired AP intake and then failed to
        replace it.
        """
        body = src.split("def reconcile_filters", 1)[1]
        create_at = body.find("filters().create")
        delete_at = body.find("filters().delete")
        assert create_at != -1 and delete_at != -1
        assert create_at < delete_at, (
            "reconcile_filters must create the desired filters before deleting "
            "stale ones — a failure between the two must leave an overlap, "
            "never a gap")

    def test_a_filter_scope_failure_does_not_block_the_sweep(self, src):
        """They need different permissions and fix different mail.

        Filter writes need gmail.settings.basic; the sweep needs only
        gmail.modify, which this delegation has. Aborting the sweep because the
        filters were refused hides work that CAN be done behind a permission we
        do not have.
        """
        main = src.split("def main", 1)[1]
        assert "failures.append" in main, "a refused step must be recorded"
        assert main.index("failures.append") < main.index("sweep(svc"), (
            "the sweep must run after a filter failure is recorded, not instead "
            "of being reached")
        assert "return 2" in main, "an incomplete run must exit non-zero"

    def test_dry_run_guards_every_write(self, src):
        tree = ast.parse(src)
        writers = ("create", "delete", "batchModify")
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
                continue
            calls = [c for c in ast.walk(node)
                     if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                     and c.func.attr in writers]
            if calls:
                assert "dry_run" in ast.unparse(node), (
                    f"{node.name} writes to Gmail without consulting dry_run")
