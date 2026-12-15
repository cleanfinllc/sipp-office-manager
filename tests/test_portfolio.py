"""Phase 7 — Portfolio resolution and switcher tests.

Membership truth lives in config/entities.json (portfolio_id per entity);
config/portfolios.json defines the holding companies only.
"""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _clear_caches():
    from core.portfolio import _load_json
    _load_json.cache_clear()


def _cfg(name: str) -> dict:
    """Read the same config the app reads (config/local/ wins over the template).

    Assertions here are derived from that file rather than hardcoded, so the
    suite is valid both for a real tenant and for the CHANGE_ME template.
    """
    from core.config_loader import config_path
    with open(config_path(name)) as f:
        return json.load(f)


def _portfolios() -> list[dict]:
    return _cfg("portfolios.json").get("portfolios", [])


def _entities() -> list[dict]:
    return _cfg("entities.json").get("entities", [])


def _entity_by_portfolio(pid: str) -> list[dict]:
    return [e for e in _entities() if e.get("portfolio_id") == pid]


class TestPortfolioConfig:
    """Verify portfolios.json + entities.json structure."""

    def test_portfolios_json_exists(self):
        from core.config_loader import config_path
        assert config_path("portfolios.json").is_file()

    def test_portfolios_json_valid(self):
        assert _portfolios(), "no portfolios defined"

    def test_portfolio_fields(self):
        for p in _portfolios():
            assert "id" in p, f"Missing id in {p}"
            assert "legal_name" in p, f"Missing legal_name in {p}"
            # membership must NOT be duplicated here — entities.json owns it
            assert "members" not in p, f"members does not belong in portfolios.json: {p}"

    def test_portfolio_ids_unique(self):
        ids = [p["id"] for p in _portfolios()]
        assert len(ids) == len(set(ids)), f"duplicate portfolio ids: {ids}"

    def test_every_entity_has_known_portfolio(self):
        pids = {p["id"] for p in _portfolios()}
        for e in _entities():
            assert e.get("portfolio_id") in pids, \
                f"entity {e.get('legal_name')} has unknown portfolio_id {e.get('portfolio_id')}"


class TestPortfolioResolution:
    """core/portfolio.py resolve_portfolio (config-driven, real entity names)."""

    def test_resolve_every_entity_to_its_configured_portfolio(self):
        """Each entity must resolve to the portfolio_id its config declares."""
        from core.portfolio import resolve_portfolio
        _clear_caches()
        by_id = {p["id"]: p for p in _portfolios()}
        checked = 0
        for e in _entities():
            legal = e.get("legal_name")
            pid_expected = e.get("portfolio_id")
            if not legal or not pid_expected:
                continue
            pid, pname = resolve_portfolio(legal)
            assert pid == pid_expected, f"{legal} resolved to {pid}, expected {pid_expected}"
            assert pname == by_id[pid_expected]["legal_name"]
            checked += 1
        assert checked, "no entities with portfolio_id to resolve"

    def test_resolve_unknown_returns_none(self):
        from core.portfolio import resolve_portfolio
        _clear_caches()
        pid, pname = resolve_portfolio("NONEXISTENT LLC")
        assert pid is None
        assert pname is None


class TestPortfolioLLCNames:
    """llc_names_for_portfolio derives membership from entities.json."""

    def test_membership_matches_entities_config(self):
        """Every portfolio's LLC list must equal its entities.json membership."""
        from core.portfolio import llc_names_for_portfolio
        _clear_caches()
        checked = 0
        for p in _portfolios():
            expected = {e["legal_name"] for e in _entity_by_portfolio(p["id"])
                        if e.get("legal_name")}
            if not expected:
                continue
            assert set(llc_names_for_portfolio(p["id"])) == expected, \
                f"membership mismatch for {p['id']}"
            checked += 1
        assert checked, "no portfolio has entity members configured"

    def test_unknown_portfolio_empty(self):
        from core.portfolio import llc_names_for_portfolio
        _clear_caches()
        # unknown config id → config gives nothing; DB fallback also returns []
        assert llc_names_for_portfolio("port_nonexistent") == []


class TestMonitoringProvider:
    """AE pipelines must be able to skip non-AlsoEnergy entities."""

    def test_provider_matches_config_for_every_entity(self):
        from core.portfolio import monitoring_provider, is_alsoenergy_entity
        _clear_caches()
        checked = 0
        for e in _entities():
            legal = e.get("legal_name")
            declared = e.get("monitoring_provider")
            if not legal or not declared:
                continue
            assert monitoring_provider(legal) == declared
            assert is_alsoenergy_entity(legal) is (declared == "alsoenergy")
            checked += 1
        if not checked:
            pytest.skip("no entity declares monitoring_provider")

    def test_non_alsoenergy_entity_is_excluded(self):
        """AE pipelines must be able to skip non-AlsoEnergy entities."""
        from core.portfolio import is_alsoenergy_entity
        _clear_caches()
        other = next((e for e in _entities()
                      if e.get("monitoring_provider") not in (None, "alsoenergy")), None)
        if other is None:
            pytest.skip("all configured entities use AlsoEnergy")
        assert is_alsoenergy_entity(other["legal_name"]) is False


class TestDataAnalystPortfolio:
    """Test data_analyst has portfolio-aware method."""

    def test_answer_for_portfolio_exists(self):
        from core.data_analyst import DataAnalyst
        assert hasattr(DataAnalyst, "answer_for_portfolio")

    def test_portfolios_in_module_tables(self):
        from core.data_analyst import _MODULE_TABLES
        assert "portfolios" in _MODULE_TABLES["om"]

    def test_portfolio_in_schema_context(self):
        from core.data_analyst import SCHEMA_CONTEXT
        assert "om.portfolios" in SCHEMA_CONTEXT
        assert "portfolio_id" in SCHEMA_CONTEXT


class TestPortfolioRolesAuth:
    """Phase 8 — DashboardUser per-portfolio role semantics (pure unit tests)."""

    def _user(self, roles=(), pf_roles=None):
        from core.auth import DashboardUser
        return DashboardUser(
            id=99, email="t@example.com", display_name="T",
            roles=frozenset(roles),
            portfolio_roles={p: frozenset(r) for p, r in (pf_roles or {}).items()},
        )

    def test_platform_admin_sees_everything(self):
        u = self._user(roles=("admin",))
        assert u.is_platform_admin
        assert u.has_role("finance", portfolio="port_2")
        assert u.entitled_portfolios() is None  # None = all

    def test_portfolio_scoped_role(self):
        u = self._user(pf_roles={"port_1": ("finance",)})
        assert u.has_role("finance", portfolio="port_1")
        assert not u.has_role("finance", portfolio="port_2")
        assert u.entitled_portfolios() == {"port_1"}

    def test_no_portfolio_param_uses_union(self):
        u = self._user(pf_roles={"port_1": ("finance",),
                                 "port_2": ("analyst",)})
        assert u.has_role("finance")          # held somewhere
        assert u.has_role("analyst")
        assert not u.has_role("field_ops")
        assert u.entitled_portfolios() == {"port_1", "port_2"}
        assert u.entitled_portfolios("analyst") == {"port_2"}

    def test_deny_by_default(self):
        u = self._user()  # no global roles, no grants
        assert not u.is_platform_admin
        assert not u.has_role("finance")
        assert not u.has_role("finance", portfolio="port_1")
        assert u.entitled_portfolios() == set()

    def test_global_legacy_role_does_not_grant_specific_portfolio(self):
        # global non-admin roles count only when NO portfolio is specified
        u = self._user(roles=("finance",))
        assert u.has_role("finance")
        assert not u.has_role("finance", portfolio="port_1")


class TestScopedRowFilter:
    """Phase 8 — DuckDB analyst hard row-filter (pure)."""

    def _scope(self, **kw):
        base = {"llcs": set(), "names": set(), "site_ids": set(),
                "storage_ids": set(), "ae_site_names": set(), "incident_ids": set(),
                "invoice_ids": set()}
        base.update(kw)
        return base

    def test_llc_key_filter(self):
        from core.data_analyst import _filter_scoped_rows
        rows = [{"project_co": "A", "x": 1}, {"project_co": "B", "x": 2},
                {"project_co": None, "x": 3}]
        out = _filter_scoped_rows(rows, self._scope(llcs={"A"}))
        assert [r["x"] for r in out] == [1]

    def test_site_key_filter(self):
        from core.data_analyst import _filter_scoped_rows
        rows = [{"site_id": 1, "x": 1}, {"site_id": 2, "x": 2},
                {"site_id": None, "x": 3}]
        out = _filter_scoped_rows(rows, self._scope(site_ids={1}))
        assert [r["x"] for r in out] == [1]

    def test_storage_key_filter(self):
        from core.data_analyst import _filter_scoped_rows
        rows = [{"storage_id": 7, "x": 1}, {"storage_id": 8, "x": 2}]
        out = _filter_scoped_rows(rows, self._scope(storage_ids={8}))
        assert [r["x"] for r in out] == [2]

    def test_ae_site_name_and_entity_and_incident_keys(self):
        from core.data_analyst import _filter_scoped_rows
        sc = self._scope(ae_site_names={"Entity5 Grange"},
                         names={"Entity1"}, incident_ids={5})
        assert len(_filter_scoped_rows(
            [{"ae_site_name": "Entity5 Grange"}, {"ae_site_name": "X"}], sc)) == 1
        assert len(_filter_scoped_rows(
            [{"entity": "Entity1"}, {"entity": "Entity2"}], sc)) == 1
        assert len(_filter_scoped_rows(
            [{"incident_id": 5}, {"incident_id": 6}], sc)) == 1

    def test_billed_to_llc_key(self):
        from core.data_analyst import _filter_scoped_rows
        sc = self._scope(names={"R1001"})
        rows = [{"billed_to_llc": "R1001"}, {"billed_to_llc": "Entity 1 LLC"}]
        assert len(_filter_scoped_rows(rows, sc)) == 1

    def test_a_table_with_no_owner_key_is_empty_for_a_scoped_session(self):
        """Default-deny. Run logs, debt and lease schedules, reserve balances
        and the vendor directory carry no owner key; they used to pass through
        whole to a user entitled to one portfolio."""
        from core.data_analyst import _filter_scoped_rows
        rows = [{"run_id": 1}, {"run_id": 2}]
        assert _filter_scoped_rows(rows, self._scope(llcs={"A"})) == []
        assert _filter_scoped_rows(rows, self._scope(llcs={"A"}),
                                   ("office_manager", "runs")) == []

    def test_shared_market_data_is_readable_by_a_scoped_session(self):
        from core.data_analyst import _filter_scoped_rows
        rows = [{"node": "N1", "lmp": 31.2}]
        assert _filter_scoped_rows(rows, self._scope(llcs={"A"}),
                                   ("om", "market_price_daily")) == rows

    def test_ap_po_match_is_closed_not_filtered_by_ar_invoice_ids(self):
        """Its invoice_id is an AP id; matching it against the AR ids in scope
        would let a coincidental id through."""
        from core.data_analyst import _filter_scoped_rows
        rows = [{"invoice_id": 5, "po_id": 1}]
        assert _filter_scoped_rows(rows, self._scope(invoice_ids={5}),
                                   ("ap", "po_match")) == []
