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
