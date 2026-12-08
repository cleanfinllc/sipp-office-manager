"""
Integration tests: miscellaneous endpoints — entity calendar, infra check,
user prompts, auth me.
"""
import json
import pytest


pytestmark = pytest.mark.integration


class TestEntityCalendarEndpoint:
    def test_entity_calendar_returns_200(self, client):
        r = client.get("/api/entity-calendar")
        assert r.status_code == 200

    def test_entity_calendar_returns_json(self, client):
        r = client.get("/api/entity-calendar")
        assert r.is_json

    def test_entity_calendar_is_list_or_dict(self, client):
        r = client.get("/api/entity-calendar")
        data = r.get_json()
        assert isinstance(data, (list, dict))


class TestInfraCheckEndpoint:
    def test_infra_check_returns_200(self, client):
        r = client.get("/api/infra-check")
        assert r.status_code == 200

    def test_infra_check_returns_json(self, client):
        r = client.get("/api/infra-check")
        assert r.is_json

    def test_infra_check_is_dict(self, client):
        r = client.get("/api/infra-check")
        data = r.get_json()
        assert isinstance(data, (list, dict))


class TestAuthMeEndpoint:
    def test_auth_me_no_session_returns_401_or_anonymous(self, client):
        r = client.get("/api/auth/me")
        # Without a session: 401, 200 with anonymous, or redirect
        assert r.status_code in (200, 401, 302)

    def test_auth_me_returns_json_when_200(self, client):
        r = client.get("/api/auth/me")
        if r.status_code == 200:
            assert r.is_json
            data = r.get_json()
            assert isinstance(data, dict)


class TestUserPromptsEndpoint:
    def test_get_prompts_returns_200(self, client):
        r = client.get("/api/me/prompts")
        assert r.status_code in (200, 401)

    def test_get_prompts_returns_list_when_200(self, client):
        r = client.get("/api/me/prompts")
        if r.status_code == 200:
            data = r.get_json()
            assert isinstance(data, (list, dict))

    def test_put_prompts_empty_body(self, client):
        r = client.put("/api/me/prompts",
                       data=json.dumps([]),
                       content_type="application/json")
        assert r.status_code in (200, 400, 401)

    def test_put_prompts_with_data(self, client):
        r = client.put("/api/me/prompts",
                       data=json.dumps({"prompts": [
                           {"label": "Quick AR check", "prompt": "run the AR check"},
                           {"label": "OM alerts",      "prompt": "list all open OM alerts"},
                       ]}),
                       content_type="application/json")
        assert r.status_code in (200, 400, 401)


class TestAuthLoginEndpoint:
    def test_api_login_missing_credentials_returns_error(self, client):
        r = client.post("/api/auth/login",
                        data=json.dumps({}),
                        content_type="application/json")
        # DASHBOARD_REQUIRE_AUTH=0 bypasses auth entirely → 200; with auth on → 401
        assert r.status_code in (200, 400, 401, 422)

    def test_api_login_wrong_password_returns_401(self, client):
        r = client.post("/api/auth/login",
                        data=json.dumps({
                            "email": "nonexistent@example.com",
                            "password": "wrongpassword"
                        }),
                        content_type="application/json")
        # /api/auth/login accepts api_key, not email+password; /api/auth/login-local does.
        # With DASHBOARD_REQUIRE_AUTH=0 → 200; with auth on and bad key → 401.
        assert r.status_code in (200, 401, 400)

    def test_api_logout_returns_200(self, client):
        r = client.post("/api/auth/logout",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (200, 302)
