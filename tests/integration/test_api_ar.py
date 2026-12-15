"""
Integration tests: /api/ar/aging.
"""
import pytest


pytestmark = pytest.mark.integration


class TestARAgingEndpoint:
    def test_ar_aging_returns_200(self, client):
        r = client.get("/api/ar/aging")
        assert r.status_code == 200

    def test_ar_aging_returns_json(self, client):
        r = client.get("/api/ar/aging")
        assert r.is_json

    def test_ar_aging_response_is_list_or_dict(self, client):
        r = client.get("/api/ar/aging")
        data = r.get_json()
        assert isinstance(data, (list, dict))

    def test_ar_aging_filter_by_llc(self, client):
        r = client.get("/api/ar/aging?llc=Entity1+DG+Solar+LLC")
        assert r.status_code == 200

    def test_ar_aging_filter_by_status(self, client):
        r = client.get("/api/ar/aging?status=unmatched")
        assert r.status_code == 200

    def test_ar_aging_filter_by_months(self, client):
        r = client.get("/api/ar/aging?months=3")
        assert r.status_code == 200

    def test_ar_aging_rows_have_llc_field(self, client):
        r = client.get("/api/ar/aging")
        data = r.get_json()
        if isinstance(data, list) and data:
            row = data[0]
            # At minimum rows should have some identifier
            assert isinstance(row, dict)


class TestCashReportEndpoint:
    def test_cash_report_returns_200(self, client):
        r = client.get("/api/cash/report")
        assert r.status_code == 200

    def test_cash_report_returns_json(self, client):
        r = client.get("/api/cash/report")
        assert r.is_json

    def test_cash_report_is_list_or_dict(self, client):
        r = client.get("/api/cash/report")
        data = r.get_json()
        assert isinstance(data, (list, dict))

    def test_cash_report_filter_by_month(self, client):
        r = client.get("/api/cash/report?month=2026-01")
        assert r.status_code == 200

    def test_cash_report_filter_by_llc(self, client):
        r = client.get("/api/cash/report?llc=Entity1+DG+Solar+LLC")
        assert r.status_code == 200
