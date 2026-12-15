"""Request budgeter — daily caps become named refusals, not 429s."""
from __future__ import annotations

import threading

import pytest


@pytest.fixture()
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("ENERGY_BUDGET_STORE", str(tmp_path / "budgets.json"))
    return tmp_path / "budgets.json"


def test_charge_counts_and_refuses_over_limit(store):
    from core.providers.monitoring.budget import BudgetExhausted, charge, spent
    for i in range(3):
        charge("solaredge", "site-1", daily_limit=3)
    assert spent("solaredge", "site-1") == 3
    with pytest.raises(BudgetExhausted, match="solaredge"):
        charge("solaredge", "site-1", daily_limit=3)
    # a refused charge burns nothing
    assert spent("solaredge", "site-1") == 3


def test_scopes_are_independent(store):
    from core.providers.monitoring.budget import charge, spent
    charge("solaredge", "site-1", daily_limit=5)
    charge("solaredge", "site-2", daily_limit=5)
    assert spent("solaredge", "site-1") == 1
    assert spent("solaredge", "site-2") == 1


def test_no_limit_means_counted_not_refused(store):
    from core.providers.monitoring.budget import charge, spent
    for _ in range(10):
        charge("alsoenergy", "site-1", daily_limit=0)
    assert spent("alsoenergy", "site-1") == 10


def test_concurrent_charges_do_not_lose_counts(store):
    from core.providers.monitoring.budget import charge, spent
    threads = [threading.Thread(target=lambda: charge("p", "s", daily_limit=0))
               for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert spent("p", "s") == 20


def test_solaredge_adapter_charges_budget(monkeypatch, tmp_path):
    """The budgeter must sit in the adapter's request path — decorative
    budgeting protects nothing."""
    monkeypatch.setenv("ENERGY_BUDGET_STORE", str(tmp_path / "budgets.json"))
    from core.providers.monitoring.budget import BudgetExhausted
    from core.providers.monitoring.solaredge import SolarEdgeAdapter

    a = SolarEdgeAdapter(api_key="k")

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"list": []}

    monkeypatch.setattr("httpx.get", lambda *args, **kw: _Resp())
    # tiny limit via explicit config injection
    monkeypatch.setattr(
        "core.providers.monitoring.budget.provider_budgets",
        lambda p: {"daily_request_budget_per_site": 2})
    a.discover_devices("77")
    a.discover_devices("77")
    from core.providers.monitoring import budget as budget_mod
    assert budget_mod.spent("solaredge", "77") == 2
    with pytest.raises(BudgetExhausted):
        a._get("/equipment/77/list", {}, budget_scope="77")
