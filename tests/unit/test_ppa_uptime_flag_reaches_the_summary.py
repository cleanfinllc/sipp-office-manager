"""Two defects the first post-deploy agent sweep found (2026-11-10).

1. The PPA pipeline summary and status email said "Billing flags: 0 (none)" /
   "Billing Checks Passed" for October 2026 while step 2 had flagged a site at
   0% uptime for six days. The uptime flag never left step 2's log.
2. ``lender_packager`` with no ``--portfolio`` (the default run) built and
   uploaded the pack, then crashed inserting NULL into the NOT NULL
   ``report_packs.project_co``.
"""
from __future__ import annotations

import json
from pathlib import Path

from core import ppa_uptime_flags as uf
from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
PPA = ROOT / "modules" / "ppa-invoicing" / "scripts"
COLOURS = {"ok": "#28a745", "fail": "#cb2431", "warning": "#e36209"}


def _sidecar(tmp_path, site_results, month="2026-10"):
    (tmp_path / f"{month}_processing_metadata.json").write_text(
        json.dumps({"site_results": site_results}))
    return tmp_path


DEAD = {"site": "Dead Site (West)", "llc": "Entity 1 LLC", "billing_issue": True,
        "billing_issue_days": [[f"10/{d}/2026", 0.0] for d in range(26, 32)]}
FINE = {"site": "Fine Site", "llc": "Entity 2 LLC", "billing_issue": False,
        "billing_issue_days": []}


class TestReadingTheSidecar:
    def test_flagged_site_comes_back_with_its_days(self, tmp_path):
        issues = uf.read_uptime_billing_issues(_sidecar(tmp_path, [DEAD, FINE]), "2026-10")
        assert [i["site"] for i in issues] == ["Dead Site (West)"]
        assert len(issues[0]["days"]) == 6 and issues[0]["days"][0] == ("10/26/2026", 0.0)

    def test_no_flag_is_an_empty_list(self, tmp_path):
        assert uf.read_uptime_billing_issues(_sidecar(tmp_path, [FINE]), "2026-10") == []

    def test_missing_or_broken_sidecar_is_unknown_not_none_found(self, tmp_path):
        assert uf.read_uptime_billing_issues(tmp_path, "2026-10") is None
        (tmp_path / "2026-10_processing_metadata.json").write_text("{not json")
        assert uf.read_uptime_billing_issues(tmp_path, "2026-10") is None
        (tmp_path / "2026-10_processing_metadata.json").write_text("{}")
        assert uf.read_uptime_billing_issues(tmp_path, "2026-10") is None


class TestWhatTheHumanSees:
    def test_a_flag_is_in_the_subject_the_console_line_and_the_email(self, tmp_path):
        issues = uf.read_uptime_billing_issues(_sidecar(tmp_path, [DEAD]), "2026-10")
        assert "CHECK BILLING: 1 site(s)" in uf.subject_tag(issues)
        assert "1 site(s)" in uf.summary_line(issues) and "none" not in uf.summary_line(issues)
        assert "Dead Site (West)" in uf.detail_lines(issues)[0]
        block = uf.html_section(issues, COLOURS)
        assert "Dead Site (West)" in block and "10/26/2026" in block
        assert "nothing was adjusted automatically" in block

    def test_clean_month_adds_nothing(self):
        assert uf.subject_tag([]) == "" and uf.html_section([], COLOURS) == ""
        assert "none" in uf.summary_line([])

    def test_unknown_never_reads_as_a_pass(self):
        assert "not checked" in uf.subject_tag(None)
        assert "UNKNOWN" in uf.summary_line(None)
        assert "NOT AVAILABLE" in uf.html_section(None, COLOURS)

    def test_site_names_are_escaped_in_html(self):
        block = uf.html_section([{"site": "<b>x</b>", "llc": "L", "days": []}], COLOURS)
        assert "<b>x</b>" not in block


class TestBothReadersUseIt:
    def test_pipeline_status_email_reads_the_flag_into_body_and_subject(self):
        src = (PPA / "run-pipeline.py").read_text()
        assert 'data["uptime_billing_issues"] = read_uptime_billing_issues(' in src
        assert "_uptime_html(" in src and "_uptime_tag(" in src
        assert "Billing Checks Passed" not in src, \
            "the PDF checks must not be titled as the whole billing check"

    def test_step3_console_summary_prints_the_uptime_line(self):
        src = (PPA / "3-download-and-send-invoices.py").read_text()
        assert "Uptime billing issue:" in src and "read_uptime_billing_issues(" in src

    def test_nothing_here_touches_an_invoice(self):
        src = (ROOT / "core" / "ppa_uptime_flags.py").read_text().lower()
        for word in ("billing_adjustments", "insert into", "update ", "get_connection"):
            assert word not in src


class TestLenderPackOwner:
    def test_owner_is_never_empty(self):
        lp = load_script(ROOT / "modules" / "lender-packager" / "scripts" /
                         "run_lender_packager.py", "lender_packager_owner_test")
        assert lp.pack_owner_label("port_x", "portfolio") == "port_x"
        assert lp.pack_owner_label("", "portfolio") == "all_portfolio"
        assert lp.pack_owner_label(None, "spv") == "all_spv"
        assert lp.pack_owner_label("  ", "") == "all_portfolio"

    def test_the_insert_no_longer_passes_none(self):
        src = (ROOT / "modules" / "lender-packager" / "scripts" /
               "run_lender_packager.py").read_text()
        assert "args.portfolio or None" not in src
        assert src.count("pack_owner,") >= 2
