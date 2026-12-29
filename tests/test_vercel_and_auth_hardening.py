"""Unit and integration tests for Vercel deployment compatibility and authentication hardening."""

import pytest
from flask import session
from app import create_app
from app.config import resolve_database_uri, resolve_engine_options
from app.extensions import db
from app.models.user import User, UserRole
from app.services.user_service import UserService
from unittest.mock import patch


def test_database_uri_mysql_normalization(monkeypatch):
    """Ensure standard cloud MySQL URIs (mysql://) are automatically rewritten to mysql+pymysql://."""
    monkeypatch.setenv("DATABASE_URL", "mysql://admin:secret123@db.example.com:3306/dronedb")
    normalized = resolve_database_uri()
    assert normalized == "mysql+pymysql://admin:secret123@db.example.com:3306/dronedb"


def test_database_uri_postgres_normalization(monkeypatch):
    """Ensure postgres:// is normalized to postgresql://."""
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@host:5432/db")
    normalized = resolve_database_uri()
    assert normalized == "postgresql://user:pass@host:5432/db"


def test_database_engine_options():
    """Ensure correct engine options are generated per dialect."""
    sqlite_opts = resolve_engine_options("sqlite:///:memory:")
    assert "pool_size" not in sqlite_opts
    assert sqlite_opts["pool_pre_ping"] is True

    mysql_opts = resolve_engine_options("mysql+pymysql://user:pass@localhost/db")
    assert mysql_opts["pool_size"] == 5
    assert mysql_opts["pool_recycle"] == 280
    assert mysql_opts["pool_pre_ping"] is True


def test_health_check_endpoint(client):
    """Verify /api/health returns minimal public health status without leaking database details."""
    res = client.get("/api/health")
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "healthy"
    assert "service" in data
    assert "version" in data
    # Public health check must NOT leak database internals
    assert "database" not in data
    assert "host" not in data
    assert "tables" not in data
    assert "user_count" not in data


def test_login_page_no_publicly_exposed_credentials(client):
    """Verify that demonstration passwords are NOT rendered publicly on the login page."""
    res = client.get("/login")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "AdminSecurePassword123!" not in html
    assert "OperatorSecurePassword123!" not in html
    assert "RequesterSecurePassword123!" not in html
    assert "demo-credentials-box" not in html


def test_login_database_error_graceful_handling(client, monkeypatch):
    """Verify that a database failure during authentication displays a clean 503 instead of 500 crash."""
    def broken_authenticate(email, password):
        raise ConnectionError("Simulated database network timeout")

    monkeypatch.setattr(UserService, "authenticate", broken_authenticate)

    res = client.post("/login", data={"email": "requester@hospital.org", "password": "AnyPassword123!"})
    assert res.status_code == 503
    html = res.get_data(as_text=True)
    assert "Authentication service is temporarily unavailable" in html


def test_successful_login_and_role_redirect(client):
    """Verify successful login redirects to the correct role dashboard."""
    # Seed a test admin
    user = User(
        full_name="Admin Test",
        email="testadmin@emergencydrone.org",
        password="TestAdminPassword123!",
        role=UserRole.ADMIN.value,
    )
    db.session.add(user)
    db.session.commit()

    res = client.post(
        "/login",
        data={"email": "testadmin@emergencydrone.org", "password": "TestAdminPassword123!"},
        follow_redirects=False,
    )
    assert res.status_code == 302
    assert "/dashboard" in res.headers["Location"]


def test_vercel_middleware_route_rewrites(client):
    """Verify that VercelServerlessMiddleware unpacks __route query parameters accurately."""
    # Simulation of Vercel serverless request rewritten to /api/index.py?__route=/api/health
    res = client.get("/api/index.py?__route=/api/health")
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "healthy"

    # Simulation of Vercel serverless request rewritten to /api/index.py?__route=/login&next=%2Fdashboard
    res = client.get("/api/index.py?__route=/login&next=%2Fdashboard")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'name="next" value="/dashboard"' in html


def test_vercel_env_defaults_to_production_without_sqlite_fallback(monkeypatch):
    """When VERCEL=1 and FLASK_ENV is unset, resolve_database_uri must not fall back to local SQLite."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_HOST", raising=False)
    monkeypatch.delenv("DB_USER", raising=False)
    monkeypatch.delenv("DB_NAME", raising=False)
    monkeypatch.delenv("ALLOW_SQLITE_IN_PRODUCTION", raising=False)

    assert resolve_database_uri() == ""


def test_serverless_localhost_check_parses_hostname(monkeypatch):
    """Serverless localhost guard must inspect parsed hostname, not raw substrings in credentials/path."""
    from app.config import ProductionConfig, validate_production_environment

    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")

    # Remote host whose database name contains 'localhost' should be permitted
    monkeypatch.setenv("DATABASE_URL", "mysql+pymysql://u:p@db.remote.example.com:3306/localhost_app")
    validate_production_environment(ProductionConfig)

    # IPv6 loopback host must be rejected on Vercel
    monkeypatch.setenv("DATABASE_URL", "mysql+pymysql://u:p@[::1]:3306/dronedb")
    with pytest.raises(ValueError, match=r"DATABASE_URL points to localhost/127\.0\.0\.1"):
        validate_production_environment(ProductionConfig)


def test_production_app_boots_with_valid_remote_config(monkeypatch):
    """Production app factory boots cleanly when strong SECRET_KEY and remote DATABASE_URL are set."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")
    monkeypatch.setenv("DATABASE_URL", "mysql://u:p@db.remote.example.com:3306/dronedb")

    prod_app = create_app("production")
    assert prod_app.config["SQLALCHEMY_DATABASE_URI"] == "mysql+pymysql://u:p@db.remote.example.com:3306/dronedb"
    assert prod_app.config["SESSION_COOKIE_SECURE"] is True
    assert prod_app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert prod_app.config["WTF_CSRF_ENABLED"] is True

    c = prod_app.test_client()
    assert c.get("/api/index.py?__route=/login&next=%2Fdashboard").status_code == 200
    assert c.get("/api/index.py?__route=/debug-vercel").status_code == 404
    assert c.get("/api/index.py?__route=/api/debug-vercel").status_code == 404


def test_production_app_fails_closed_without_required_env(monkeypatch):
    """Production app factory must continue to reject missing SECRET_KEY / DATABASE_URL (Phase 32)."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_HOST", raising=False)
    monkeypatch.delenv("DB_USER", raising=False)
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    monkeypatch.delenv("DB_NAME", raising=False)
    monkeypatch.delenv("ALLOW_SQLITE_IN_PRODUCTION", raising=False)

    with pytest.raises(ValueError, match="FATAL CONFIGURATION ERROR"):
        create_app("production")


def test_explicit_sqlite_rejected_in_production_and_vercel(monkeypatch):
    """Explicit SQLite URLs must be rejected in production and unconditionally on Vercel."""
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")
    monkeypatch.delenv("ALLOW_SQLITE_IN_PRODUCTION", raising=False)

    # Non-Vercel production rejects explicit SQLite
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///instance/prod_forbidden.db")
    with pytest.raises(ValueError, match="Accidental SQLite database detected in production"):
        create_app("production")

    # Vercel rejects SQLite unconditionally even if ALLOW_SQLITE_IN_PRODUCTION=1
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("ALLOW_SQLITE_IN_PRODUCTION", "1")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    with pytest.raises(ValueError, match="SQLite database URLs are prohibited on Vercel"):
        create_app("production")


def test_error_messages_do_not_leak_secrets_or_db_url(monkeypatch):
    """Configuration validation errors must never expose SECRET_KEY, passwords, or raw DATABASE_URL."""
    leaked_secret = "weak-secret-should-not-leak"
    leaked_password = "super-sensitive-db-password-999"
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("SECRET_KEY", leaked_secret)
    monkeypatch.setenv("DATABASE_URL", f"mysql+pymysql://admin:{leaked_password}@127.0.0.1:3306/dronedb")

    with pytest.raises(ValueError) as excinfo:
        create_app("production")

    msg = str(excinfo.value)
    assert leaked_secret not in msg
    assert leaked_password not in msg
    assert "mysql+pymysql://" not in msg


def test_postgres_url_normalization_and_config_validation(monkeypatch):
    """PostgreSQL URLs (postgres:// and postgresql+psycopg://) normalize and pass production validation."""
    from app.config import ProductionConfig, validate_production_environment

    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")

    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@ep-example.neon.tech:5432/neondb?sslmode=require")
    normalized = resolve_database_uri()
    assert normalized == "postgresql://u:p@ep-example.neon.tech:5432/neondb?sslmode=require"
    validate_production_environment(ProductionConfig)
    pg_opts = resolve_engine_options(normalized)
    assert pg_opts["pool_pre_ping"] is True
    assert pg_opts["pool_recycle"] == 280
    assert pg_opts["pool_size"] == 5

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@ep-example.neon.tech:5432/neondb?sslmode=require")
    explicit = resolve_database_uri()
    assert explicit == "postgresql+psycopg://u:p@ep-example.neon.tech:5432/neondb?sslmode=require"
    validate_production_environment(ProductionConfig)


def test_postgres_production_app_boot(monkeypatch):
    """Full create_app('production') boot with PostgreSQL URLs requires psycopg installed."""
    pytest.importorskip("psycopg", reason="psycopg[binary] could not be installed in local .venv (PyPI download timeout)")

    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")

    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@ep-example.neon.tech:5432/neondb?sslmode=require")
    app_pg = create_app("production")
    assert app_pg.config["SQLALCHEMY_DATABASE_URI"] == "postgresql://u:p@ep-example.neon.tech:5432/neondb?sslmode=require"

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@ep-example.neon.tech:5432/neondb?sslmode=require")
    app_pg_explicit = create_app("production")
    assert app_pg_explicit.config["SQLALCHEMY_DATABASE_URI"] == "postgresql+psycopg://u:p@ep-example.neon.tech:5432/neondb?sslmode=require"
    assert app_pg_explicit.test_client().get("/login").status_code == 200


def test_serverless_rejects_all_loopback_hosts(monkeypatch):
    """All loopback/wildcard hosts (localhost, 127.0.0.1, ::1, 0.0.0.0) must be rejected on Vercel."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")

    for host in ("localhost", "127.0.0.1", "[::1]", "0.0.0.0"):
        monkeypatch.setenv("DATABASE_URL", f"mysql+pymysql://u:p@{host}:3306/dronedb")
        with pytest.raises(ValueError, match=r"DATABASE_URL points to localhost/127\.0\.0\.1"):
            create_app("production")

