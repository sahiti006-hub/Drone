"""Automated tests for login-free Public Demonstration Mode direct entry and safety guards."""

import pytest

from app import create_app
from app.extensions import db
from app.models.delivery_request import DeliveryRequest
from app.models.drone import Drone, DroneStatus
from app.models.drone_booking import DroneBooking
from app.models.payment_transaction import PaymentTransaction
from app.models.user import User, UserRole
from app.services.auth_service import PUBLIC_DEMO_EMAIL, PUBLIC_DEMO_NAME
from app.services.drone_availability_service import DroneAvailabilityService
from app.services.weather_intelligence_service import WeatherIntelligenceService


@pytest.fixture
def demo_app():
    app = create_app("testing")
    app.config["PUBLIC_DEMO_MODE"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        # Seed a real private customer user + private booking to prove demo mode NEVER exposes it
        real_user = User(
            full_name="Private Customer",
            email="private_real@hospital.org",
            password="Password123!",
            role=UserRole.REQUESTER.value,
        )
        drone = Drone(
            drone_code="PDEMO-DR-01",
            model_name="AeroMed X6",
            maximum_payload_kg=5.0,
            battery_capacity_wh=1000.0,
            current_battery_wh=980.0,
            cruise_speed_kmh=60.0,
            status=DroneStatus.AVAILABLE.value,
        )
        db.session.add_all([real_user, drone])
        db.session.commit()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def demo_client(demo_app):
    return demo_app.test_client()


def test_root_and_direct_pages_open_without_login_or_auth_buttons(demo_client, demo_app):
    # Root renders dashboard directly (HTTP 200, NO redirect to /login!)
    root_resp = demo_client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert root_resp.status_code == 200
    html = root_resp.get_data(as_text=True)
    assert "DroneDispatch Demo User" in html
    assert "PUBLIC DEMONSTRATION" in html
    assert "Sign In" not in html
    assert "Sign Out" not in html
    assert "Development Mode" not in html

    # All direct URLs open without redirecting to /login
    for path in (
        "/dashboard",
        "/booking/new",
        "/booking/history",
        "/analytics/deliveries",
        "/notifications",
        "/developer/dashboard",
        "/analytics",
    ):
        resp = demo_client.get(path, follow_redirects=True)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        body = resp.get_data(as_text=True)
        assert "/login" not in resp.request.path
        assert "Sign Out" not in body
        assert "Sign In to Console" not in body

    # /login and /logout never display login screens — redirect straight to dashboard
    login_resp = demo_client.get("/login", follow_redirects=False)
    assert login_resp.status_code in (301, 302)
    assert "/dashboard" in login_resp.headers["Location"]

    logout_resp = demo_client.post("/logout", follow_redirects=False)
    assert logout_resp.status_code in (301, 302)
    assert "/dashboard" in logout_resp.headers["Location"]


def test_demo_user_isolated_and_admin_mutations_blocked(demo_client, demo_app):
    with demo_app.app_context():
        real_user = User.query.filter_by(email="private_real@hospital.org").first()
        WeatherIntelligenceService.clear_demonstration_scenario()
        res = DroneAvailabilityService.search_available_drones(
            requester_id=real_user.id,
            pickup_lat=12.9716,
            pickup_lng=77.5946,
            dest_lat=12.9352,
            dest_lng=77.6245,
            cargo_weight_kg=1.0,
        )
        priv_booking = DroneAvailabilityService.confirm_and_lock_booking(
            quote_id=res["available_drones"][0]["quote_id"],
            requester_id=real_user.id,
        )
        priv_booking_id = priv_booking.id

    # Demo user CANNOT view or pay another real customer's booking/payment
    assert demo_client.get(f"/booking/{priv_booking_id}").status_code == 403
    assert demo_client.get(f"/payment/{priv_booking_id}").status_code == 403
    assert demo_client.post(f"/payment/{priv_booking_id}/process", json={"payment_method": "SIMULATED_UPI"}).status_code == 403

    # Demo user CANNOT execute destructive admin/bulk operations
    assert demo_client.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).status_code == 403
    assert demo_client.post("/admin/pricing").status_code in (403, 404, 405)

    # Verify dedicated demo user record is separate from real customer accounts
    with demo_app.app_context():
        demo_user = User.query.filter_by(email=PUBLIC_DEMO_EMAIL).first()
        assert demo_user is not None
        assert demo_user.full_name == PUBLIC_DEMO_NAME
        assert demo_user.email != "private_real@hospital.org"
        assert demo_user.role == UserRole.REQUESTER.value


def test_booking_and_payment_validations_still_enforced_in_demo_mode(demo_client, demo_app):
    # Ensure a second available drone exists with small capacity
    with demo_app.app_context():
        d = Drone.query.filter_by(drone_code="PDEMO-DR-01").first()
        d.status = DroneStatus.MAINTENANCE.value
        db.session.commit()
        WeatherIntelligenceService.clear_demonstration_scenario()

    search_resp = demo_client.post(
        "/booking/search",
        json={
            "pickup_latitude": 12.9716,
            "pickup_longitude": 77.5946,
            "destination_latitude": 12.9352,
            "destination_longitude": 77.6245,
            "cargo_weight_kg": 1.0,
            "cargo_category": "MEDICAL_HEALTHCARE",
            "priority": "HIGH",
        },
    )
    assert search_resp.status_code == 200
    data = search_resp.get_json()["data"]
    assert data["summary"]["available_count"] == 0
    assert data["summary"]["limited_count"] == 0

    unavail_q = data["unavailable_drones"][0]["quote_id"]
    confirm_resp = demo_client.post("/booking/confirm", json={"quote_id": unavail_q})
    assert confirm_resp.status_code in (400, 409)
    with demo_app.app_context():
        assert DroneBooking.query.count() == 0
        assert PaymentTransaction.query.count() == 0


def test_production_vercel_reads_public_demo_mode_env(monkeypatch):
    """Under ProductionConfig + VERCEL=1, PUBLIC_DEMO_MODE=1 enables demo mode at startup while keeping prod guards."""
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("STORAGE_BACKEND", "sqlalchemy")
    monkeypatch.setenv("SECRET_KEY", "a" * 40)
    monkeypatch.setenv("DATABASE_URL", "mysql+pymysql://demo_user:placeholder@db.example.invalid:3306/dronedispatch")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "1")

    prod_app = create_app("production")
    prod_app.config["WTF_CSRF_ENABLED"] = False
    assert prod_app.config["PUBLIC_DEMO_MODE"] is True

    client = prod_app.test_client()
    # Non-HTML root payload must not advertise /login in demo mode
    root_json = client.get("/", headers={"Accept": "application/json"})
    assert root_json.status_code == 200
    assert "login" not in root_json.get_json()

    # Auth endpoints redirect to /dashboard instead of rendering login screens
    for method, path in (
        ("GET", "/login"),
        ("POST", "/login"),
        ("GET", "/login/dev"),
        ("POST", "/login/dev"),
        ("GET", "/logout"),
        ("POST", "/logout"),
    ):
        resp = client.open(path, method=method, follow_redirects=False)
        assert resp.status_code in (301, 302), f"{method} {path} returned {resp.status_code}"
        assert "/dashboard" in resp.headers["Location"]

    # Production restriction: emergency dev simulation console remains strictly blocked on Vercel even in demo mode
    from app.services.emergency_safety_service import EmergencySafetyService
    with pytest.raises(PermissionError):
        EmergencySafetyService.set_sim_scenario("strong_wind")


def test_production_vercel_preserves_normal_auth_when_demo_mode_disabled(monkeypatch):
    """When PUBLIC_DEMO_MODE=0 under ProductionConfig + VERCEL=1, normal authentication remains active."""
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("STORAGE_BACKEND", "sqlalchemy")
    monkeypatch.setenv("SECRET_KEY", "a" * 40)
    monkeypatch.setenv("DATABASE_URL", "mysql+pymysql://demo_user:placeholder@db.example.invalid:3306/dronedispatch")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "0")

    prod_app = create_app("production")
    assert prod_app.config["PUBLIC_DEMO_MODE"] is False

    client = prod_app.test_client()
    root_html = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert root_html.status_code in (301, 302)
    assert "/login" in root_html.headers["Location"]

    login_html = client.get("/login")
    assert login_html.status_code == 200
    assert b"Sign In" in login_html.data


def test_production_demo_mode_renders_dashboard_without_auth_ui(monkeypatch, tmp_path):
    """Full HTML render under ProductionConfig with PUBLIC_DEMO_MODE=1 shows demo banner and no Sign In / Sign Out."""
    sqlite_path = tmp_path / "prod_demo.db"
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("STORAGE_BACKEND", "sqlalchemy")
    monkeypatch.setenv("ALLOW_SQLITE_IN_PRODUCTION", "1")
    monkeypatch.setenv("SECRET_KEY", "b" * 40)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{sqlite_path}")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "1")

    prod_app = create_app("production")
    prod_app.config["WTF_CSRF_ENABLED"] = False
    assert prod_app.config["PUBLIC_DEMO_MODE"] is True

    with prod_app.app_context():
        db.create_all()
        client = prod_app.test_client()
        resp = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "PUBLIC DEMONSTRATION" in html
        assert "DroneDispatch Demo User" in html
        assert "Sign In" not in html
        assert "Sign Out" not in html
        assert "Development Mode" not in html

        # Admin-only mutation and production emergency sim console remain strictly blocked
        assert client.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).status_code == 403
        assert client.post("/api/emergencies/sim-scenario", json={"scenario_key": "strong_wind"}).status_code == 403
        db.session.remove()


def test_testing_config_remains_isolated_from_public_demo_env(monkeypatch):
    """TestingConfig stays PUBLIC_DEMO_MODE=False even when PUBLIC_DEMO_MODE=1 is set in env."""
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "1")
    t_app = create_app("testing")
    assert t_app.config["PUBLIC_DEMO_MODE"] is False

