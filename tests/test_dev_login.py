"""Tests for temporary development-only role-based login."""

import json
import pytest
from app.extensions import db
from app.models.user import User, UserRole
from app.services.dev_auth_service import DevAuthService


DEV_PASSWORDS = {
    "DEVELOPER": "TempDevPass-Dev-2026!",
    "ADMIN": "TempDevPass-Admin-2026!",
    "OPERATOR": "TempDevPass-Op-2026!",
    "REQUESTER": "TempDevPass-Req-2026!",
}

DEV_EMAILS = {
    "DEVELOPER": "dev@local.invalid",
    "ADMIN": "admin@dev.local.invalid",
    "OPERATOR": "operator@dev.local.invalid",
    "REQUESTER": "requester@dev.local.invalid",
}

EXPECTED_DASHBOARDS = {
    "DEVELOPER": "/developer/dashboard",
    "ADMIN": "/admin/dashboard",
    "OPERATOR": "/operator/dashboard",
    "REQUESTER": "/requester/dashboard",
}


def _enable_dev_env(monkeypatch):
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("ENABLE_DEV_LOGIN", "1")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_EMAIL", DEV_EMAILS["DEVELOPER"])
    monkeypatch.setenv("DEV_LOGIN_ADMIN_EMAIL", DEV_EMAILS["ADMIN"])
    monkeypatch.setenv("DEV_LOGIN_OPERATOR_EMAIL", DEV_EMAILS["OPERATOR"])
    monkeypatch.setenv("DEV_LOGIN_REQUESTER_EMAIL", DEV_EMAILS["REQUESTER"])
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_PASSWORD", DEV_PASSWORDS["DEVELOPER"])
    monkeypatch.setenv("DEV_LOGIN_ADMIN_PASSWORD", DEV_PASSWORDS["ADMIN"])
    monkeypatch.setenv("DEV_LOGIN_OPERATOR_PASSWORD", DEV_PASSWORDS["OPERATOR"])
    monkeypatch.setenv("DEV_LOGIN_REQUESTER_PASSWORD", DEV_PASSWORDS["REQUESTER"])


@pytest.mark.parametrize("role", ["DEVELOPER", "ADMIN", "OPERATOR", "REQUESTER"])
def test_dev_login_all_four_roles_redirect_and_show_indicator(client, monkeypatch, role):
    """All 4 roles can sign in with temporary dev credentials, land on their dashboard, and see DEV badge."""
    _enable_dev_env(monkeypatch)
    users_before = User.query.count()

    # Login screen renders role cards without exposing passwords
    login_page = client.get("/login")
    assert login_page.status_code == 200
    login_html = login_page.get_data(as_text=True)
    assert "Development Mode" in login_html
    assert f"{role.title()} Login" in login_html
    for pwd in DEV_PASSWORDS.values():
        assert pwd not in login_html

    # Submit valid temporary credentials for this role
    resp = client.post(
        "/login/dev",
        data={
            "dev_role": role,
            "dev_email": DEV_EMAILS[role],
            "dev_password": DEV_PASSWORDS[role],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/dashboard" in resp.headers["Location"]

    # Follow /dashboard -> role-specific dashboard
    dash_redirect = client.get(resp.headers["Location"], follow_redirects=False)
    assert dash_redirect.status_code == 302
    assert EXPECTED_DASHBOARDS[role] in dash_redirect.headers["Location"]

    dash = client.get(dash_redirect.headers["Location"])
    assert dash.status_code == 200
    dash_html = dash.get_data(as_text=True)
    assert "DEVELOPMENT MODE" in dash_html
    for pwd in DEV_PASSWORDS.values():
        assert pwd not in dash_html

    # Zero fake database users created
    assert User.query.count() == users_before

    # Logout clears session cleanly
    logout_resp = client.post("/logout", follow_redirects=False)
    assert logout_resp.status_code == 302
    assert "/login" in logout_resp.headers["Location"]

    after_logout = client.get(EXPECTED_DASHBOARDS[role], follow_redirects=False)
    assert after_logout.status_code == 302
    assert "/login" in after_logout.headers["Location"]


def test_dev_login_invalid_credentials_rejected(client, monkeypatch):
    """Wrong temporary password or wrong email returns 401 and retains role and email."""
    _enable_dev_env(monkeypatch)
    resp = client.post(
        "/login/dev",
        data={
            "dev_role": "ADMIN",
            "dev_email": DEV_EMAILS["ADMIN"],
            "dev_password": "wrong-password",
        },
    )
    assert resp.status_code == 401
    html = resp.get_data(as_text=True)
    assert "Invalid temporary development credentials" in html
    assert f'value="{DEV_EMAILS["ADMIN"]}"' in html
    assert 'id="devRoleInput" value="ADMIN"' in html

    with client.session_transaction() as sess:
        assert not sess.get("dev_login")

    wrong_email = client.post(
        "/login/dev",
        data={
            "dev_role": "ADMIN",
            "dev_email": "wrong@local.invalid",
            "dev_password": DEV_PASSWORDS["ADMIN"],
        },
    )
    assert wrong_email.status_code == 401
    assert "Invalid temporary development credentials" in wrong_email.get_data(as_text=True)


def test_dev_login_unconfigured_role_fails_closed(client, monkeypatch):
    """Missing role password returns 503 with zero fallback to hardcoded credentials."""
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("DEV_LOGIN_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(
        "app.services.dev_auth_service.DEV_CONFIG_FILE",
        DevAuthService.__module__ and __import__("pathlib").Path("/nonexistent/dev_auth.local.json"),
    )

    resp = client.post(
        "/login/dev",
        data={"dev_role": "ADMIN", "dev_email": DEV_EMAILS["ADMIN"], "dev_password": "anything"},
    )
    assert resp.status_code == 503
    assert "not configured" in resp.get_data(as_text=True)


def test_dev_login_blocked_in_production_mode(client, monkeypatch):
    """Development login is unconditionally blocked when FLASK_ENV=production even with ENABLE_DEV_LOGIN=1."""
    _enable_dev_env(monkeypatch)
    monkeypatch.setenv("FLASK_ENV", "production")

    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "Development Mode" not in login_page.get_data(as_text=True)

    assert client.get("/login/dev").status_code == 404
    resp = client.post(
        "/login/dev",
        data={
            "dev_role": "DEVELOPER",
            "dev_email": DEV_EMAILS["DEVELOPER"],
            "dev_password": DEV_PASSWORDS["DEVELOPER"],
        },
    )
    assert resp.status_code == 404


def test_dev_login_blocked_on_vercel(client, monkeypatch):
    """Development login is unconditionally blocked on Vercel even with ENABLE_DEV_LOGIN=1."""
    _enable_dev_env(monkeypatch)
    monkeypatch.setenv("VERCEL", "1")

    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "Development Mode" not in login_page.get_data(as_text=True)

    assert client.get("/login/dev").status_code == 404
    resp = client.post(
        "/login/dev",
        data={
            "dev_role": "ADMIN",
            "dev_email": DEV_EMAILS["ADMIN"],
            "dev_password": DEV_PASSWORDS["ADMIN"],
        },
    )
    assert resp.status_code == 404


def test_dev_session_invalidated_if_production_activated(client, monkeypatch):
    """A pre-existing dev session cookie is immediately cleared and denied outside dev mode."""
    _enable_dev_env(monkeypatch)
    login_resp = client.post(
        "/login/dev",
        data={
            "dev_role": "ADMIN",
            "dev_email": DEV_EMAILS["ADMIN"],
            "dev_password": DEV_PASSWORDS["ADMIN"],
        },
        follow_redirects=False,
    )
    assert login_resp.status_code == 302

    # Switch to production mode with same session cookie
    monkeypatch.setenv("FLASK_ENV", "production")
    blocked = client.get("/admin/dashboard", follow_redirects=False)
    assert blocked.status_code == 302
    assert "/login" in blocked.headers["Location"]


def test_dev_login_supports_gitignored_local_config_file(client, monkeypatch, tmp_path):
    """DevAuthService loads credentials from dev_auth.local.json when env vars are unset."""
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("DEV_LOGIN_DEVELOPER_PASSWORD", raising=False)
    monkeypatch.delenv("DEV_LOGIN_DEVELOPER_EMAIL", raising=False)

    cfg_file = tmp_path / "dev_auth.local.json"
    cfg_file.write_text(
        json.dumps({"developer": {"password": "FileScopedDevPassword!99", "email": "filedev@local.invalid", "full_name": "File Dev"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.services.dev_auth_service.DEV_CONFIG_FILE", cfg_file)

    resp = client.post(
        "/login/dev",
        data={
            "dev_role": "DEVELOPER",
            "dev_email": "  FILEDEV@LOCAL.INVALID  ",
            "dev_password": "FileScopedDevPassword!99",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_dev_session_cannot_access_db_write_endpoints(client, monkeypatch):
    """Dev sessions cannot insert fake saved locations or delivery requests with user_id=0."""
    _enable_dev_env(monkeypatch)
    client.post(
        "/login/dev",
        data={
            "dev_role": "REQUESTER",
            "dev_email": DEV_EMAILS["REQUESTER"],
            "dev_password": DEV_PASSWORDS["REQUESTER"],
        },
    )

    get_locs = client.get("/api/saved-locations")
    assert get_locs.status_code == 200

    post_locs = client.post(
        "/api/saved-locations",
        json={"label": "Test Hub", "latitude": 12.97, "longitude": 77.59},
    )
    assert post_locs.status_code == 403


def test_existing_db_login_still_works_without_dev_badge(client, monkeypatch):
    """Standard database-backed user login continues working and does not display Development Mode badge."""
    _enable_dev_env(monkeypatch)
    user = User(
        full_name="Real Requester",
        email="realreq@hospital.org",
        password="RealUserPassword2026!",
        role=UserRole.REQUESTER.value,
    )
    db.session.add(user)
    db.session.commit()

    resp = client.post(
        "/login",
        data={"email": "realreq@hospital.org", "password": "RealUserPassword2026!"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Real Requester" in html
    assert "id=\"devModeIndicator\"" not in html


def test_dev_login_cross_role_mismatch_and_unmodified_password(client, monkeypatch):
    """Cross-role mismatch and altered password whitespace must fail (401); GET /login/dev redirects in dev."""
    _enable_dev_env(monkeypatch)

    # GET /login/dev redirects cleanly to /login?dev=1#devLoginSection in development instead of 405
    get_dev = client.get("/login/dev", follow_redirects=False)
    assert get_dev.status_code == 302
    assert "dev=1" in get_dev.headers["Location"]
    assert get_dev.headers["Location"].endswith("#devLoginSection")
    focused_page = client.get("/login?dev=1")
    assert focused_page.status_code == 200
    assert "focused-dev-panel" in focused_page.get_data(as_text=True)

    # Missing email fails with 400
    missing_email = client.post(
        "/login/dev",
        data={"dev_role": "ADMIN", "dev_password": DEV_PASSWORDS["ADMIN"]},
    )
    assert missing_email.status_code == 400

    # Using DEVELOPER password/email for ADMIN role must fail
    mismatch_pwd = client.post(
        "/login/dev",
        data={"dev_role": "ADMIN", "dev_email": DEV_EMAILS["ADMIN"], "dev_password": DEV_PASSWORDS["DEVELOPER"]},
    )
    assert mismatch_pwd.status_code == 401

    mismatch_email = client.post(
        "/login/dev",
        data={"dev_role": "ADMIN", "dev_email": DEV_EMAILS["DEVELOPER"], "dev_password": DEV_PASSWORDS["ADMIN"]},
    )
    assert mismatch_email.status_code == 401

    # Passwords are NEVER stripped or modified during comparison
    spaced_pwd = client.post(
        "/login/dev",
        data={
            "dev_role": "OPERATOR",
            "dev_email": DEV_EMAILS["OPERATOR"],
            "dev_password": f"  {DEV_PASSWORDS['OPERATOR']}\n",
        },
        follow_redirects=False,
    )
    assert spaced_pwd.status_code == 401

    # Email IS normalized (strip + lowercase)
    normalized_ok = client.post(
        "/login/dev",
        data={
            "dev_role": "OPERATOR",
            "dev_email": f"  {DEV_EMAILS['OPERATOR'].upper()}  ",
            "dev_password": DEV_PASSWORDS["OPERATOR"],
        },
        follow_redirects=False,
    )
    assert normalized_ok.status_code == 302
    assert "/dashboard" in normalized_ok.headers["Location"]


def test_dev_login_local_config_file_all_four_roles_end_to_end(client, monkeypatch):
    """All 4 roles from local dev_auth.local.json authenticate via POST /login/dev without printing credentials."""
    from pathlib import Path

    cfg_path = Path(__file__).resolve().parent.parent / "dev_auth.local.json"
    if not cfg_path.exists():
        pytest.skip("dev_auth.local.json not present in this environment")

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    for role in ("DEVELOPER", "ADMIN", "OPERATOR", "REQUESTER"):
        monkeypatch.delenv(f"DEV_LOGIN_{role}_PASSWORD", raising=False)
        monkeypatch.delenv(f"DEV_LOGIN_{role}_EMAIL", raising=False)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    for role_lower in ("developer", "admin", "operator", "requester"):
        role = role_lower.upper()
        email = cfg[role_lower]["email"]
        pwd = cfg[role_lower]["password"]

        ok = client.post(
            "/login/dev",
            data={"dev_role": role, "dev_email": email.upper(), "dev_password": pwd},
            follow_redirects=False,
        )
        assert ok.status_code == 302
        dash_redir = client.get(ok.headers["Location"], follow_redirects=False)
        assert EXPECTED_DASHBOARDS[role] in dash_redir.headers["Location"]
        dash = client.get(dash_redir.headers["Location"])
        assert dash.status_code == 200
        assert "DEVELOPMENT MODE" in dash.get_data(as_text=True)

        client.post("/logout", follow_redirects=False)
        after = client.get(EXPECTED_DASHBOARDS[role], follow_redirects=False)
        assert after.status_code == 302
        assert "/login" in after.headers["Location"]

    # Local config file is never exposed over HTTP
    assert client.get("/dev_auth.local.json").status_code == 404
    assert client.get("/static/../dev_auth.local.json").status_code == 404
