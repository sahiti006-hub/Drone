"""End-to-end tests for drone availability enforcement, payment checkout, and notifications center."""

from decimal import Decimal
import pytest

from app.extensions import db
from app.models.drone import Drone, DroneStatus
from app.models.drone_booking import DroneBooking, BookingStatus
from app.models.notification import Notification
from app.models.payment_transaction import PaymentTransaction, PaymentStatus
from app.models.user import User, UserRole
from app.services.drone_availability_service import (
    DroneAvailabilityService,
    ConcurrencyLockError,
    InfeasibleBookingError,
)
from app.services.notification_service import NotificationService
from app.services.payment_service import PaymentService, InvalidPaymentStateError
from app.services.weather_intelligence_service import WeatherIntelligenceService


@pytest.fixture
def wf_setup(app):
    u1 = User(full_name="Alice Hospital", email="alice_wf@hosp.org", password="Password123!", role=UserRole.REQUESTER.value)
    u2 = User(full_name="Bob Clinic", email="bob_wf@hosp.org", password="Password123!", role=UserRole.REQUESTER.value)
    admin = User(full_name="Admin User", email="admin_wf@hosp.org", password="Password123!", role=UserRole.ADMIN.value)
    d_ok = Drone(
        drone_code="WF-DRONE-OK",
        model_name="AeroMed X6",
        maximum_payload_kg=5.0,
        battery_capacity_wh=1000.0,
        current_battery_wh=980.0,
        cruise_speed_kmh=60.0,
        status=DroneStatus.AVAILABLE.value,
    )
    d_low = Drone(
        drone_code="WF-DRONE-LOW",
        model_name="AeroMed Mini",
        maximum_payload_kg=5.0,
        battery_capacity_wh=1000.0,
        current_battery_wh=20.0,
        cruise_speed_kmh=60.0,
        status=DroneStatus.AVAILABLE.value,
    )
    d_maint = Drone(
        drone_code="WF-DRONE-MAINT",
        model_name="AeroMed Heavy",
        maximum_payload_kg=10.0,
        battery_capacity_wh=1200.0,
        current_battery_wh=1200.0,
        cruise_speed_kmh=60.0,
        status=DroneStatus.MAINTENANCE.value,
    )
    db.session.add_all([u1, u2, admin, d_ok, d_low, d_maint])
    db.session.commit()
    WeatherIntelligenceService.clear_demonstration_scenario()
    return u1, u2, admin, d_ok, d_low, d_maint


def _login(client, email, password="Password123!"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


def _search(user_id, weight=1.5):
    return DroneAvailabilityService.search_available_drones(
        requester_id=user_id,
        pickup_lat=12.9716,
        pickup_lng=77.5946,
        dest_lat=12.9352,
        dest_lng=77.6245,
        cargo_weight_kg=weight,
    )


def test_unavailable_drone_quotes_are_rejected_and_not_charged(app, wf_setup):
    u1, _, _, _, d_low, d_maint = wf_setup
    res = _search(u1.id, weight=1.5)
    unavail_by_code = {c["drone_code"]: c["quote_id"] for c in res["unavailable_drones"]}
    assert "WF-DRONE-LOW" in unavail_by_code
    assert "WF-DRONE-MAINT" in unavail_by_code

    # Attempting to confirm a low-battery drone must fail & create no booking or payment
    with pytest.raises(InfeasibleBookingError) as exc:
        DroneAvailabilityService.confirm_and_lock_booking(unavail_by_code["WF-DRONE-LOW"], u1.id)
    assert "No suitable drone is currently available" in str(exc.value)
    assert DroneBooking.query.filter_by(requester_id=u1.id).count() == 0
    assert PaymentTransaction.query.filter_by(requester_id=u1.id).count() == 0

    # A BOOKING_REJECTED notification must be persisted
    notifs = NotificationService.get_notifications_for_user(u1.id, u1.role, category="BOOKING")
    assert any(n.notification_type == "BOOKING_REJECTED" for n in notifs)

    # Maintenance drone must also be rejected
    with pytest.raises(ConcurrencyLockError):
        DroneAvailabilityService.confirm_and_lock_booking(unavail_by_code["WF-DRONE-MAINT"], u1.id)
    assert DroneBooking.query.filter_by(requester_id=u1.id).count() == 0


def test_heavy_payload_exceeds_capacity_rejected(app, wf_setup):
    u1, _, _, d_ok, _, _ = wf_setup
    res = _search(u1.id, weight=7.5)
    assert len(res["available_drones"]) == 0
    ok_quote = next(c["quote_id"] for c in res["unavailable_drones"] if c["drone_code"] == "WF-DRONE-OK")
    with pytest.raises(InfeasibleBookingError):
        DroneAvailabilityService.confirm_and_lock_booking(ok_quote, u1.id)
    assert db.session.get(Drone, d_ok.id).status == DroneStatus.AVAILABLE.value
    assert DroneBooking.query.count() == 0


def test_concurrent_booking_cannot_double_reserve_drone(app, wf_setup):
    u1, u2, _, d_ok, _, _ = wf_setup
    q1 = next(c["quote_id"] for c in _search(u1.id)["available_drones"] if c["drone_code"] == "WF-DRONE-OK")
    q2 = next(c["quote_id"] for c in _search(u2.id)["available_drones"] if c["drone_code"] == "WF-DRONE-OK")

    booking1 = DroneAvailabilityService.confirm_and_lock_booking(q1, u1.id)
    assert booking1.id is not None
    assert db.session.get(Drone, d_ok.id).status == DroneStatus.RESERVED.value

    with pytest.raises(ConcurrencyLockError):
        DroneAvailabilityService.confirm_and_lock_booking(q2, u2.id)

    assert DroneBooking.query.count() == 1
    assert DroneBooking.query.first().requester_id == u1.id


def test_booking_to_payment_flow_and_rbac(client, app, wf_setup):
    u1, u2, _, d_ok, _, _ = wf_setup
    q1 = next(c["quote_id"] for c in _search(u1.id)["available_drones"] if c["drone_code"] == "WF-DRONE-OK")

    # Requester 1 confirms booking -> MUST redirect to /payment/<booking_id>
    _login(client, u1.email)
    resp = client.post("/booking/confirm", json={"quote_id": q1, "weather_acknowledged": True})
    assert resp.status_code == 201
    payload = resp.get_json()
    booking_id = payload["booking_id"]
    assert payload["redirect_url"] == f"/payment/{booking_id}"
    assert payload["payment_url"] == f"/payment/{booking_id}"

    # Initial PENDING payment transaction created automatically
    pending_txns = PaymentTransaction.query.filter_by(booking_id=booking_id).all()
    assert len(pending_txns) == 1
    assert pending_txns[0].payment_status == PaymentStatus.PENDING.value

    # Payment page renders cleanly with backend fare & dev simulator banner
    pay_get = client.get(f"/payment/{booking_id}")
    assert pay_get.status_code == 200
    assert b"Local Development Payment Simulator" in pay_get.data
    assert b"WF-DRONE-OK" in pay_get.data

    # Simulate payment failure -> booking remains unpaid & retryable
    fail_resp = client.post(
        f"/payment/{booking_id}/process",
        json={"payment_method": "SIMULATED_CARD", "simulate_failure": True, "amount": 1.00},
    )
    assert fail_resp.status_code == 200
    fail_data = fail_resp.get_json()
    assert fail_data["status"] == "failed"
    assert fail_data["transaction"]["payment_status"] == PaymentStatus.FAILED.value
    # Server ignored client-supplied tampered amount of 1.00!
    booking = db.session.get(DroneBooking, booking_id)
    assert Decimal(str(fail_data["transaction"]["final_amount"])) == Decimal(str(booking.final_price))
    assert booking.status == BookingStatus.CONFIRMED.value

    # Retry with explicit idempotency key -> succeeds & redirects to /booking/<id>
    idem_key = f"TEST-IDEM-{booking_id}"
    ok_resp = client.post(
        f"/payment/{booking_id}/process",
        json={"payment_method": "SIMULATED_UPI", "idempotency_key": idem_key, "amount": 0.01},
    )
    assert ok_resp.status_code == 200
    ok_data = ok_resp.get_json()
    assert ok_data["status"] == "success"
    assert ok_data["redirect_url"] == f"/booking/{booking_id}"
    assert Decimal(str(ok_data["transaction"]["final_amount"])) == Decimal(str(booking.final_price))

    # Duplicate submission with same key is idempotent (no duplicate txn)
    dup_resp = client.post(
        f"/payment/{booking_id}/process",
        json={"payment_method": "SIMULATED_UPI", "idempotency_key": idem_key},
    )
    assert dup_resp.status_code == 200
    assert dup_resp.get_json()["transaction"]["id"] == ok_data["transaction"]["id"]

    # Unauthorized requester u2 cannot view or pay u1's booking
    client.post("/logout")
    _login(client, u2.email)
    assert client.get(f"/payment/{booking_id}").status_code == 403
    assert client.post(f"/payment/{booking_id}/process", json={"payment_method": "SIMULATED_UPI"}).status_code == 403
    assert client.get(f"/booking/quote/{q1}").status_code == 403


def test_unpaid_cancellation_releases_drone_and_cancels_payment(app, wf_setup):
    u1, _, _, d_ok, _, _ = wf_setup
    q1 = next(c["quote_id"] for c in _search(u1.id)["available_drones"] if c["drone_code"] == "WF-DRONE-OK")
    booking = DroneAvailabilityService.confirm_and_lock_booking(q1, u1.id)
    assert db.session.get(Drone, d_ok.id).status == DroneStatus.RESERVED.value

    res = PaymentService.cancel_booking_with_policy(booking.id, reason="Plan changed")
    assert res["status"] == "CANCELLED_UNPAID"
    assert db.session.get(Drone, d_ok.id).status == DroneStatus.AVAILABLE.value
    assert db.session.get(DroneBooking, booking.id).status == BookingStatus.CANCELLED.value
    assert booking.latest_payment.payment_status == PaymentStatus.CANCELLED.value
    notifs = NotificationService.get_notifications_for_user(u1.id, u1.role, category="BOOKING")
    assert any(n.notification_type == "BOOKING_CANCELLED" for n in notifs)


def test_notifications_center_crud_and_isolation(client, app, wf_setup):
    u1, u2, _, _, _, _ = wf_setup
    n1 = NotificationService.create_notification(
        user_id=u1.id,
        notification_type="PAYMENT_SUCCESS",
        title="Alice Payment OK",
        message="Receipt for Alice.",
        severity="SUCCESS",
    )
    # Deduplication prevents duplicate unread notification
    n1_dup = NotificationService.create_notification(
        user_id=u1.id,
        notification_type="PAYMENT_SUCCESS",
        title="Alice Payment OK",
        message="Receipt for Alice.",
        severity="SUCCESS",
    )
    assert n1_dup.id == n1.id

    n2 = NotificationService.create_notification(
        user_id=u2.id,
        notification_type="BOOKING_CONFIRMED",
        title="Bob Secret Booking",
        message="Private booking for Bob.",
        severity="INFO",
    )

    _login(client, u1.email)
    # Notifications center page opens cleanly
    page_resp = client.get("/notifications")
    assert page_resp.status_code == 200
    assert b"Alice Payment OK" in page_resp.data
    assert b"Bob Secret Booking" not in page_resp.data

    # API filters by category & unread
    api_resp = client.get("/api/notifications?category=PAYMENT&status=unread")
    assert api_resp.status_code == 200
    api_data = api_resp.get_json()
    assert api_data["unread_count"] == 1
    assert len(api_data["notifications"]) == 1

    # Cannot mark or delete Bob's notification
    assert client.post(f"/api/notifications/{n2.id}/read").status_code == 404
    assert client.delete(f"/api/notifications/{n2.id}").status_code == 403

    # Mark Alice's read -> unread -> read-all -> delete
    r1 = client.post(f"/api/notifications/{n1.id}/read")
    assert r1.status_code == 200
    assert r1.get_json()["unread_count"] == 0

    r2 = client.post(f"/api/notifications/{n1.id}/unread")
    assert r2.status_code == 200
    assert r2.get_json()["unread_count"] == 1

    ra = client.post("/api/notifications/read-all")
    assert ra.status_code == 200
    assert ra.get_json()["unread_count"] == 0

    rd = client.delete(f"/api/notifications/{n1.id}")
    assert rd.status_code == 200
    assert db.session.get(Notification, n1.id) is None
    assert db.session.get(Notification, n2.id) is not None
