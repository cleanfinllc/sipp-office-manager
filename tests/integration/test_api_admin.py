"""
Integration tests: /api/admin/users — user management endpoints.
With DASHBOARD_REQUIRE_AUTH=0, all endpoints are accessible.
"""
import json
import pytest


pytestmark = pytest.mark.integration


_SENTINEL_EMAIL = "seeded_admin_integration@example.com"


class TestAdminUsersListEndpoint:
    def test_users_list_returns_200(self, client):
        r = client.get("/api/admin/users")
        assert r.status_code == 200

    def test_users_list_returns_list(self, client):
        r = client.get("/api/admin/users")
        data = r.get_json()
        assert isinstance(data, list)

    def test_users_list_contains_at_least_one_user(self, client):
        # Seed a sentinel user first (throwaway DB has 0 rows otherwise).
        client.post("/api/admin/users",
                    data=json.dumps({
                        "email": _SENTINEL_EMAIL,
                        "password": "SeededPass123!",
                        "roles": ["analyst"],
                    }),
                    content_type="application/json")
        r = client.get("/api/admin/users")
        users = r.get_json()
        assert len(users) >= 1

    def test_users_list_row_shape(self, client):
        # Seed a sentinel user first.
        client.post("/api/admin/users",
                    data=json.dumps({
                        "email": _SENTINEL_EMAIL,
                        "password": "SeededPass123!",
                        "roles": ["analyst"],
                    }),
                    content_type="application/json")
        r = client.get("/api/admin/users")
        users = r.get_json()
        if users:
            u = users[0]
            assert "email" in u
            assert "id" in u


class TestAdminCreateUserEndpoint:
    def test_create_user_missing_email_returns_error(self, client):
        r = client.post("/api/admin/users",
                        data=json.dumps({"password": "testpass123"}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_create_user_missing_password_returns_error(self, client):
        r = client.post("/api/admin/users",
                        data=json.dumps({"email": "new@example.com"}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_create_user_duplicate_email_returns_error(self, client):
        # Create the user first — this must not depend on a pre-existing row,
        # and must not leave one behind (the cleanup fixture matches
        # *_integration@example.com).
        payload = json.dumps({
            "email": "duplicate_integration@example.com",
            "password": "anotherpassword",
            "roles": ["analyst"],
        })
        client.post("/api/admin/users", data=payload, content_type="application/json")
        r = client.post("/api/admin/users", data=payload, content_type="application/json")
        assert r.status_code in (400, 409, 422, 500)

    def test_create_user_success(self, client):
        """Creating a user succeeds — on a fresh database AND on a used one.

        The email is unique per run. It used to be a fixed
        ``newuser_integration@example.com``, so the very first run created the
        row and every run after it got ``409 CONFLICT`` — the test asserted
        "creating a user works" but really asserted "this row does not exist
        yet". The session cleanup fixture that was supposed to remove it never
        committed (see tests/integration/conftest.py), so nothing ever did.

        The ``_integration@example.com`` suffix is kept because that is the
        pattern the cleanup fixture matches.
        """
        import uuid
        email = f"newuser_{uuid.uuid4().hex[:12]}_integration@example.com"
        r = client.post("/api/admin/users",
                        data=json.dumps({
                            "email": email,
                            "password": "TestPassword123!",
                            "roles": ["analyst"],
                        }),
                        content_type="application/json")
        assert r.status_code in (200, 201), (
            f"expected the user to be created, got {r.status_code}: "
            f"{r.get_data(as_text=True)[:200]}")
        data = r.get_json()
        assert isinstance(data, dict)


class TestAdminSetRolesEndpoint:
    def test_set_roles_nonexistent_user_returns_404(self, client):
        r = client.put("/api/admin/users/99999/roles",
                       data=json.dumps({"roles": ["viewer"]}),
                       content_type="application/json")
        assert r.status_code in (404, 400)

    def test_set_roles_existing_user(self, client):
        r = client.put("/api/admin/users/1/roles",
                       data=json.dumps({"roles": ["admin", "viewer"]}),
                       content_type="application/json")
        assert r.status_code in (200, 400, 404)

    def test_set_roles_invalid_role_returns_error(self, client):
        r = client.put("/api/admin/users/1/roles",
                       data=json.dumps({"roles": ["superadmin_nonexistent"]}),
                       content_type="application/json")
        assert r.status_code in (200, 400, 422)


class TestAdminResetPasswordEndpoint:
    def test_reset_password_nonexistent_user(self, client):
        r = client.put("/api/admin/users/99999/password",
                       data=json.dumps({"password": "NewPass123!"}),
                       content_type="application/json")
        assert r.status_code in (404, 400)

    def test_reset_password_missing_password(self, client):
        r = client.put("/api/admin/users/1/password",
                       data=json.dumps({}),
                       content_type="application/json")
        assert r.status_code in (400, 422)

    def test_reset_password_short_password_rejected(self, client):
        r = client.put("/api/admin/users/1/password",
                       data=json.dumps({"password": "abc"}),
                       content_type="application/json")
        assert r.status_code in (200, 400, 422)


class TestAdminDeactivateUserEndpoint:
    def test_deactivate_nonexistent_user(self, client):
        r = client.delete("/api/admin/users/99999")
        assert r.status_code in (404, 400)

    def test_deactivate_existing_user(self, client):
        """Deactivating a real user works — asserted every run, not just the first.

        Same defect as ``test_create_user_success``, with a softer symptom: the
        email was a fixed ``todelete_integration@example.com``, so after the
        first run the create returned 409 and the two ``if`` guards below
        skipped the deactivate assertion entirely. The test stayed green while
        exercising nothing — the same shape as an early ``return`` in
        ``tests/test_api_endpoints.py`` counting as a pass.
        """
        import uuid
        email = f"todelete_{uuid.uuid4().hex[:12]}_integration@example.com"
        create_r = client.post("/api/admin/users",
                               data=json.dumps({
                                   "email": email,
                                   "password": "DeleteMe123!",
                                   "roles": ["analyst"],
                               }),
                               content_type="application/json")
        assert create_r.status_code in (200, 201), (
            f"could not create the throwaway user, so the deactivate path was "
            f"never exercised: {create_r.status_code} "
            f"{create_r.get_data(as_text=True)[:200]}")
        created = create_r.get_json()
        uid = created.get("user_id") or created.get("id")
        assert uid, f"create returned no user id: {created!r}"
        r = client.delete(f"/api/admin/users/{uid}")
        assert r.status_code in (200, 204), (
            f"deactivate failed for the user we just created: {r.status_code}")


def _create_throwaway_user(client, prefix):
    """A per-run unique user; the suffix is what the session cleanup matches."""
    import uuid
    email = f"{prefix}_{uuid.uuid4().hex[:12]}_integration@example.com"
    r = client.post("/api/admin/users",
                    data=json.dumps({"email": email, "display_name": "Jhon Smiht",
                                     "password": "EditMe12345!", "roles": ["analyst"]}),
                    content_type="application/json")
    assert r.status_code in (200, 201), r.get_data(as_text=True)[:200]
    return r.get_json()["user_id"], email


def _row(client, uid):
    return next(u for u in client.get("/api/admin/users").get_json() if u["id"] == uid)


class TestAdminEditUserEndpoint:
    """The Admin page's ✎ button: a mistyped name or email can be corrected."""

    def test_edit_name_persists(self, client):
        uid, _ = _create_throwaway_user(client, "editname")
        r = client.patch(f"/api/admin/users/{uid}",
                         data=json.dumps({"display_name": "  John Smith  "}),
                         content_type="application/json")
        assert r.status_code == 200, r.get_data(as_text=True)[:200]
        assert _row(client, uid)["display_name"] == "John Smith"

    def test_edit_email_persists_and_local_login_follows(self, client):
        uid, old = _create_throwaway_user(client, "editmail")
        new = old.replace("editmail_", "fixedmail_").upper()
        r = client.patch(f"/api/admin/users/{uid}",
                         data=json.dumps({"email": new}),
                         content_type="application/json")
        assert r.status_code == 200, r.get_data(as_text=True)[:200]
        assert _row(client, uid)["email"] == new.lower()
        from core.auth import authenticate_local_user
        assert authenticate_local_user(new.lower(), "EditMe12345!") is not None
        assert authenticate_local_user(old, "EditMe12345!") is None

    def test_edit_email_to_existing_user_is_409(self, client):
        uid_a, _ = _create_throwaway_user(client, "clasha")
        _, email_b = _create_throwaway_user(client, "clashb")
        r = client.patch(f"/api/admin/users/{uid_a}",
                         data=json.dumps({"email": email_b}),
                         content_type="application/json")
        assert r.status_code == 409

    @pytest.mark.parametrize("body", [
        {}, {"display_name": "   "}, {"display_name": None},
        {"email": "not-an-email"}, {"email": "a@b"}, {"display_name": "x" * 201},
    ])
    def test_invalid_body_is_400_and_changes_nothing(self, client, body):
        uid, email = _create_throwaway_user(client, "badedit")
        r = client.patch(f"/api/admin/users/{uid}", data=json.dumps(body),
                         content_type="application/json")
        assert r.status_code == 400
        row = _row(client, uid)
        assert (row["email"], row["display_name"]) == (email, "Jhon Smiht")

    def test_edit_nonexistent_user_is_404(self, client):
        r = client.patch("/api/admin/users/99999999",
                         data=json.dumps({"display_name": "Nobody"}),
                         content_type="application/json")
        assert r.status_code == 404

    def test_google_sign_in_keeps_an_admin_edited_name(self, client, monkeypatch):
        """Google sign-in used to overwrite display_name on EVERY login, so a
        corrected name reverted the next time the user signed in."""
        monkeypatch.setenv("OAUTH_ALLOWED_DOMAIN", "example.com")
        uid, email = _create_throwaway_user(client, "googleedit")
        client.patch(f"/api/admin/users/{uid}",
                     data=json.dumps({"display_name": "Corrected Name"}),
                     content_type="application/json")
        from core.auth import get_or_create_user
        user = get_or_create_user(email, f"gid-{uid}", "Name From Google")
        assert user is not None and user.display_name == "Corrected Name"
        assert _row(client, uid)["display_name"] == "Corrected Name"
