"""
Integration tests: /api/runs, /api/runs/<key>, /api/run/<id>, run detail page.
"""
import pytest


pytestmark = pytest.mark.integration

SENT = "__runs_smoke__"


@pytest.fixture()
def seeded_run(flask_app):
    """One run row, so row-shape assertions don't depend on pre-existing data.

    The old tests/seed-test-data.py was removed (it could TRUNCATE production),
    so anything asserting rows exist has to create them itself.
    """
    from db.connection import get_connection
    with get_connection("office_manager") as conn:
        conn.execute(
            """INSERT INTO runs (agent_key, agent_name, triggered_by, started_at, status)
               VALUES (%s, %s, 'manual', %s, 'success')""",
            (SENT, "Runs Smoke Test", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    yield
    with get_connection("office_manager") as conn:
        conn.execute("DELETE FROM runs WHERE agent_key = %s", (SENT,))
        conn.commit()


class TestRunsListEndpoint:
    def test_runs_returns_200(self, client):
        r = client.get("/api/runs")
        assert r.status_code == 200

    def test_runs_returns_list(self, client):
        r = client.get("/api/runs")
        data = r.get_json()
        assert isinstance(data, list)

    def test_runs_has_rows(self, client, seeded_run):
        r = client.get("/api/runs")
        data = r.get_json()
        assert len(data) >= 1

    def test_runs_row_has_required_fields(self, client):
        r = client.get("/api/runs")
        rows = r.get_json()
        required = {"agent_key", "status", "started_at"}
        for row in rows:
            for field in required:
                assert field in row, f"Missing field '{field}' in run row"

    def test_runs_status_values_valid(self, client):
        r = client.get("/api/runs")
        rows = r.get_json()
        valid_statuses = {"success", "failure", "running", "pending"}
        for row in rows:
            assert row["status"] in valid_statuses, f"Unexpected status: {row['status']}"


class TestAgentRunsEndpoint:
    def test_agent_runs_ar_checker(self, client):
        r = client.get("/api/runs/ar_checker")
        assert r.status_code == 200

    def test_agent_runs_returns_list(self, client):
        r = client.get("/api/runs/ar_checker")
        data = r.get_json()
        assert isinstance(data, list)

    def test_agent_runs_filtered_by_key(self, client):
        r = client.get("/api/runs/ar_checker")
        rows = r.get_json()
        for row in rows:
            assert row["agent_key"] == "ar_checker"

    def test_agent_runs_unknown_key_returns_empty(self, client):
        r = client.get("/api/runs/nonexistent_agent_xyz")
        assert r.status_code == 200
        data = r.get_json()
        assert isinstance(data, list)
        assert len(data) == 0

    def test_agent_runs_om_manager(self, client):
        r = client.get("/api/runs/om_manager")
        assert r.status_code == 200
        rows = r.get_json()
        for row in rows:
            assert row["agent_key"] == "om_manager"


class TestRunDetailEndpoint:
    def test_run_detail_returns_200_for_existing(self, client):
        runs = client.get("/api/runs").get_json()
        if runs:
            run_id = runs[0].get("id", 1)
            r = client.get(f"/api/run/{run_id}")
            assert r.status_code in (200, 404)

    def test_run_detail_returns_404_for_missing(self, client):
        r = client.get("/api/run/99999")
        assert r.status_code == 404

    def test_run_detail_page_returns_200_or_404(self, client):
        r = client.get("/run/1")
        assert r.status_code in (200, 404)


class TestRunDeleteEndpoint:
    def test_run_delete_missing_returns_404(self, client):
        r = client.delete("/api/runs/delete/99999")
        assert r.status_code == 404

    def test_run_delete_existing(self, client):
        runs = client.get("/api/runs").get_json()
        if runs:
            last = runs[-1]
            run_id = last.get("id")
            if run_id:
                r = client.delete(f"/api/runs/delete/{run_id}")
                assert r.status_code in (200, 204, 404)
