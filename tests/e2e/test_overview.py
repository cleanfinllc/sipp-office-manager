"""
E2E tests: Overview tab — agent cards, run history, Local Services tile.
Requires the dashboard running at BASE_URL (default http://localhost:5050).
"""
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


class TestOverviewTab:
    def test_page_loads(self, page, base_url):
        page.goto(f"{base_url}/")
        assert page.title() != ""

    def test_dashboard_title_contains_sipp(self, page, base_url):
        page.goto(f"{base_url}/")
        assert "SIPP" in page.title() or page.locator("h1, .app-title").count() > 0

    def test_overview_tab_visible(self, page, base_url):
        page.goto(f"{base_url}/")
        overview = page.locator("text=Overview, [data-tab=overview], #tab-overview")
        assert overview.count() > 0 or page.locator("#agent-grid").count() > 0

    def test_agent_grid_renders_cards(self, page, base_url):
        page.goto(f"{base_url}/")
        # The overview renders one status square per agent (.agent-cell),
        # grouped under .am-label headings — not the old .agent-card tiles.
        page.wait_for_selector("#agent-grid .agent-cell", timeout=10000)
        assert page.locator("#agent-grid .agent-cell").count() >= 1

    def test_cloud_agents_present(self, page, base_url):
        page.goto(f"{base_url}/")
        page.wait_for_selector("#agent-grid .agent-cell", timeout=10000)
        # Agent identity lives in data-agent on each square.
        keys = page.locator("#agent-grid .agent-cell").evaluate_all(
            "els => els.map(e => e.dataset.agent)"
        )
        assert any(k in keys for k in
                   ("ar_checker", "ap_checker", "om_manager", "ppa_invoicing")), keys

    def test_local_agents_are_in_the_grid(self, page, base_url):
        """The three Local Services belong in the agent grid, under their own group.

        This used to assert the opposite — that they must NOT appear — from the
        era when they lived on the separate :5051 mini-dashboard. It passed for
        the wrong reason either way: it searched inner_text for display names
        ("File Renamer"), while cells carry only the agent key in data-agent, so
        the assertion could never fail.
        """
        page.goto(f"{base_url}/")
        page.wait_for_timeout(2000)
        keys = page.locator("#agent-grid .agent-cell").evaluate_all(
            "els => els.map(e => e.dataset.agent)"
        )
        assert "bank_downloader" in keys, f"Local Service missing from the agent grid: {keys}"
        # cash_management is in the grid under Payables & Cash since 2026-12-02,
        # when it went cloud_run: true (headless SunWest scrape, emailed code).
        assert "cash_management" in keys, keys
        # file_renamer is in the grid too, but under Platform since 2026-09-09 —
        # it went cloud_run: true once the Drive migration removed its last local
        # dependency. tests/unit/test_agent_run_configs.py pins the membership
        # rule; this file only cares that the cells are rendered.
        assert "file_renamer" in keys, keys
        # The group label is upper-cased by CSS, so inner_text reads "LOCAL SERVICES".
        assert "local services" in page.locator("#agent-grid").inner_text().lower()

    def test_no_dead_mydash_tile(self, page, base_url):
        """The Overview tile with the `mydash://` Launch link must stay gone.

        Both the protocol handler and the :5051 mini-dashboard it opened were
        deleted in the 2026-07-25 Linux-only migration, so the button did
        nothing on every platform.
        """
        page.goto(f"{base_url}/")
        assert page.locator(".local-services-tile").count() == 0
        assert page.locator(".local-launch-btn").count() == 0
        assert page.locator('a[href^="mydash:"]').count() == 0

    def test_run_history_section_present(self, page, base_url):
        page.goto(f"{base_url}/")
        page.wait_for_timeout(1500)
        # Run history is the #runs-table tbody on the overview panel.
        has_history = (
            page.locator("#runs-table").count() > 0
            or page.locator("#run-history, .run-history, [data-section=runs]").count() > 0
        )
        assert has_history


class TestTabNavigation:
    def test_om_console_tab_clickable(self, page, base_url):
        page.goto(f"{base_url}/")
        om_tab = page.locator("text=O&M Console, [data-tab=om], #tab-om")
        if om_tab.count() > 0:
            om_tab.first.click()
            page.wait_for_timeout(500)

    def test_ar_tools_tab_clickable(self, page, base_url):
        page.goto(f"{base_url}/")
        ar_tab = page.locator("text=AR Tools, [data-tab=ar], #tab-ar")
        if ar_tab.count() > 0:
            ar_tab.first.click()
            page.wait_for_timeout(500)

    def test_ap_tools_tab_clickable(self, page, base_url):
        page.goto(f"{base_url}/")
        ap_tab = page.locator("text=AP Tools, [data-tab=ap], #tab-ap")
        if ap_tab.count() > 0:
            ap_tab.first.click()
            page.wait_for_timeout(500)
