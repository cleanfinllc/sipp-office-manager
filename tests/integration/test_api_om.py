"""
Integration tests: /api/om/incidents, /api/om/dispatch, /api/inverters.
"""
import json
import pytest


pytestmark = pytest.mark.integration


class TestOMIncidentsEndpoint:
    def test_incidents_returns_200(self, client):
        r = client.get("/api/om/incidents")
        assert r.status_code == 200

    def test_incidents_returns_list(self, client):
        r = client.get("/api/om/incidents")
        data = r.get_json()
        assert isinstance(data, list)

    def test_incidents_query_param_status(self, client):
        r = client.get("/api/om/incidents?status=open")
        assert r.status_code == 200

    def test_incidents_query_param_llc(self, client):
        r = client.get("/api/om/incidents?llc=Entity1+DG+Solar+LLC")
        assert r.status_code == 200
        data = r.get_json()
        assert isinstance(data, list)

    def test_incidents_query_param_limit(self, client):
        r = client.get("/api/om/incidents?limit=5")
        assert r.status_code == 200
        data = r.get_json()
        assert isinstance(data, list)

    def test_incidents_row_shape(self, client):
        r = client.get("/api/om/incidents")
        rows = r.get_json()
        if rows:
            row = rows[0]
            # Must have at least an id/site or description field
            assert any(k in row for k in ("id", "site_name", "description", "incident_id"))


class TestOMDispatchEndpoint:
    def test_dispatch_missing_incident_id_returns_error(self, client):
        r = client.post("/api/om/dispatch",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_dispatch_invalid_incident_id_returns_error(self, client):
        r = client.post("/api/om/dispatch",
                        data=json.dumps({"incident_id": 99999}),
                        content_type="application/json")
        assert r.status_code in (400, 404, 500)

    def test_dispatch_dry_run(self, client):
        r = client.post("/api/om/dispatch",
                        data=json.dumps({"incident_id": 1, "dry_run": True}),
                        content_type="application/json")
        # Any response is acceptable — just must not 500 on a valid dry-run
        assert r.status_code in (200, 400, 404)


class TestInvertersEndpoint:
    def test_inverters_returns_200(self, client):
        r = client.get("/api/inverters")
        assert r.status_code == 200

    def test_inverters_returns_data(self, client):
        r = client.get("/api/inverters")
        data = r.get_json()
        # Endpoint returns {inverters: {region: [...]}, totals: {...}} or a list
        assert isinstance(data, (list, dict))

    def test_inverters_filter_by_llc(self, client):
        r = client.get("/api/inverters?llc=Entity1+DG+Solar+LLC")
        assert r.status_code == 200
        data = r.get_json()
        assert isinstance(data, (list, dict))


class TestGeoClustersEndpoint:
    def test_geo_clusters_returns_200(self, client):
        r = client.get("/api/geo-clusters")
        assert r.status_code == 200

    def test_geo_clusters_returns_data(self, client):
        r = client.get("/api/geo-clusters")
        data = r.get_json()
        assert isinstance(data, (list, dict))
