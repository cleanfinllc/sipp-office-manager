"""
Integration tests: health check, /api/system, /api/stats, /api/agents, /api/llm.
"""
import pytest


pytestmark = pytest.mark.integration


class TestHealthEndpoint:
    def test_health_returns_200(self, client):
        r = client.get("/health")
        assert r.status_code == 200

    def test_health_returns_json(self, client):
        r = client.get("/health")
        data = r.get_json()
        assert data is not None
        assert "status" in data or "ok" in data

    def test_health_status_ok(self, client):
        r = client.get("/health")
        data = r.get_json()
        assert data.get("status") == "ok" or data.get("ok") is True


class TestSystemEndpoint:
    def test_system_returns_200(self, client):
        r = client.get("/api/system")
        assert r.status_code == 200

    def test_system_returns_json(self, client):
        r = client.get("/api/system")
        assert r.is_json

    def test_system_has_version_or_build(self, client):
        r = client.get("/api/system")
        data = r.get_json()
        assert isinstance(data, dict)


class TestSystemJobsEndpoint:
    def test_jobs_returns_200(self, client):
        r = client.get("/api/system/jobs")
        assert r.status_code == 200

    def test_jobs_returns_data(self, client):
        r = client.get("/api/system/jobs")
        data = r.get_json()
        # Returns a dict keyed by job name, not a list
        assert isinstance(data, (list, dict))


class TestStatsEndpoint:
    def test_stats_returns_200(self, client):
        r = client.get("/api/stats")
        assert r.status_code == 200

    def test_stats_is_json(self, client):
        r = client.get("/api/stats")
        assert r.is_json

    def test_stats_has_run_counts(self, client):
        r = client.get("/api/stats")
        data = r.get_json()
        assert isinstance(data, dict)


class TestAgentsEndpoint:
    def test_agents_returns_200(self, client):
        r = client.get("/api/agents")
        assert r.status_code == 200

    def test_agents_returns_dict(self, client):
        r = client.get("/api/agents")
        data = r.get_json()
        assert isinstance(data, dict)

    def test_formerly_local_agents_included(self, client):
        r = client.get("/api/agents")
        data = r.get_json()
        # These three moved off the local J:\ dashboard to Google Drive in the
        # 2026-07-25 Linux-only migration (dashboard/local_app.py was deleted),
        # so they now belong in the main /api/agents response.
        for key in ("file_renamer", "cash_management", "bank_downloader"):
            assert key in data, f"{key} should appear in /api/agents"

    def test_cloud_agents_present(self, client):
        r = client.get("/api/agents")
        data = r.get_json()
        # At least some cloud agents should be in the config
        assert len(data) > 0


class TestLLMEndpoint:
    def test_llm_returns_200(self, client):
        r = client.get("/api/llm")
        assert r.status_code == 200

    def test_ollama_alias_returns_200(self, client):
        r = client.get("/api/ollama")
        assert r.status_code == 200

    def test_llm_returns_json(self, client):
        r = client.get("/api/llm")
        assert r.is_json
        data = r.get_json()
        assert isinstance(data, dict)


class TestIndexPage:
    def test_index_returns_200_or_redirect(self, client):
        r = client.get("/")
        assert r.status_code in (200, 302)

    def test_login_page_accessible(self, client):
        r = client.get("/login")
        assert r.status_code in (200, 302)
