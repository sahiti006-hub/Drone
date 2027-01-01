"""Comprehensive tests enforcing strict drone reservation and payment checkout guards (18 scenarios)."""

from datetime import datetime, timedelta, timezone
import pytest

from app.extensions import db
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import DroneAssignment, AssignmentStatus
from app.models.drone_booking import DroneBooking, BookingStatus
from app.models.drone_quote import DroneQuote
from app.models.payment_transaction import PaymentTransaction, PaymentStatus
from app.models.user import User, UserRole
from app.services.drone_availability_service import (
    DroneAvailabilityService,
    DroneAvailabilityError,
    ConcurrencyLockError,
    InfeasibleBookingError,
)
from app.services.payment_service import PaymentService, InvalidPaymentStateError
from app.services.weather_intelligence_service import WeatherIntelligenceService


def _mk_user(email, role=UserRole.REQUESTER.value):
    u = User(full_name=email.split("@")[0], email=email, password="Password123!", role=role)
    db.session.add(u)
    db.session.commit()
    return u


def _mk_drone(code, status=DroneStatus.AVAILABLE.value, payload=5.0, batt=1000.0, cap=1000.0):
    d = Drone(
        drone_code=code,
        model_name="GuardTest X6",
        maximum_payload_kg=payload,
        battery_capacity_wh=cap,
        current_battery_wh=batt,
        cruise_speed_kmh=60.0,
        status=status,
    )
    db.session.add(d)
    db.session.commit()
    return d


def _login(client, email):
    return client.post("/login", data={"email": email, "password": "Password123!"}, follow_redirects=False)


def _search(user_id, weight=1.5, dlat=12.9352, dlng=77.6245):
    WeatherIntelligenceService.clear_demonstration_scenario()
    return DroneAvailabilityService.search_available_drones(
        requester_id=user_id,
        pickup_lat=12.9716,
        pickup_lng=77.5946,
        dest_lat=dlat,
        dest_lng=dlng,
        cargo_weight_kg=weight,
    )


def test_01_no_available_drones_booking_rejected(app):
    u = _mk_user("g1@hosp.org")
    res = _search(u.id)
    assert res["summary"]["available_count"] == 0
    assert res["summary"]["limited_count"] == 0
    assert DroneBooking.query.count() == 0
    assert PaymentTransaction.query.count() == 0


def test_02_all_drones_reserved_rejected(app):
    u = _mk_user("g2@hosp.org")
    _mk_drone("G2-RES", status=DroneStatus.RESERVED.value)
    res = _search(u.id)
    assert len(res["available_drones"]) == 0
    q = res["unavailable_drones"][0]["quote_id"]
    with pytest.raises(ConcurrencyLockError):
        DroneAvailabilityService.confirm_and_lock_booking(q, u.id)
    assert DroneBooking.query.count() == 0
    assert PaymentTransaction.query.count() == 0


def test_03_all_drones_in_transit_rejected(app):
    u = _mk_user("g3@hosp.org")
    _mk_drone("G3-TR", status=DroneStatus.IN_TRANSIT.value)
    res = _search(u.id)
    assert len(res["available_drones"]) == 0
    q = res["unavailable_drones"][0]["quote_id"]
    with pytest.raises(ConcurrencyLockError):
        DroneAvailabilityService.confirm_and_lock_booking(q, u.id)
    assert DroneBooking.query.count() == 0
    assert PaymentTransaction.query.count() == 0


def test_04_insufficient_battery_rejected(app):
    u = _mk_user("g4@hosp.org")
    _mk_drone("G4-LOW", batt=15.0, cap=1000.0)
    res = _search(u.id)
    q = res["unavailable_drones"][0]["quote_id"]
    with pytest.raises(InfeasibleBookingError):
        DroneAvailabilityService.confirm_and_lock_booking(q, u.id)
    assert PaymentTransaction.query.count() == 0


def test_05_insufficient_payload_rejected(app):
    u = _mk_user("g5@hosp.org")
    _mk_drone("G5-SM", payload=2.0)
    res = _search(u.id, weight=4.5)
    q = res["unavailable_drones"][0]["quote_id"]
    with pytest.raises(InfeasibleBookingError):
        DroneAvailabilityService.confirm_and_lock_booking(q, u.id)
    assert PaymentTransaction.query.count() == 0


def test_06_invalid_route_rejected(app):
    u = _mk_user("g6@hosp.org")
    _mk_drone("G6-OK")
    with pytest.raises(DroneAvailabilityError):
        DroneAvailabilityService.search_available_drones(
            requester_id=u.id,
            pickup_lat=12.9716,
            pickup_lng=77.5946,
            dest_lat=12.9716,
            dest_lng=77.5946,
            cargo_weight_kg=1.0,
        )


def test_07_drone_becomes_unavailable_after_quote_rejected(app):
    u = _mk_user("g7@hosp.org")
    d = _mk_drone("G7-RACE")
    q = _search(u.id)["available_drones"][0]["quote_id"]
    # Mutate drone state AFTER quote was generated
    d.status = DroneStatus.MAINTENANCE.value
    db.session.commit()
    with pytest.raises(ConcurrencyLockError):
        DroneAvailabilityService.confirm_and_lock_booking(q, u.id)
    assert DroneBooking.query.count() == 0
    assert PaymentTransaction.query.count() == 0


def test_08_two_simultaneous_requests_only_one_succeeds(app):
    u1 = _mk_user("g8a@hosp.org")
    u2 = _mk_user("g8b@hosp.org")
    d = _mk_drone("G8-LOCK")
    q1 = _search(u1.id)["available_drones"][0]["quote_id"]
    q2 = _search(u2.id)["available_drones"][0]["quote_id"]
    b1 = DroneAvailabilityService.confirm_and_lock_booking(q1, u1.id)
    assert b1.id is not None
    assert db.session.get(Drone, d.id).status == DroneStatus.RESERVED.value
    with pytest.raises(ConcurrencyLockError):
        DroneAvailabilityService.confirm_and_lock_booking(q2, u2.id)
    assert DroneBooking.query.count() == 1
    assert PaymentTransaction.query.count() == 1


def test_09_to_12_rejected_and_unreserved_payment_blocked(client, app):
    u = _mk_user("g9@hosp.org")
    d = _mk_drone("G9-DR")
    q = _search(u.id)["available_drones"][0]["quote_id"]
    b = DroneAvailabilityService.confirm_and_lock_booking(q, u.id)

    # Simulate broken/unreserved state (e.g., drone released without valid assignment)
    d.status = DroneStatus.AVAILABLE.value
    for asg in DroneAssignment.query.filter_by(delivery_request_id=b.delivery_request_id).all():
        asg.status = AssignmentStatus.ABORTED.value
    db.session.commit()

    _login(client, u.email)
    # 11: Direct GET payment checkout without valid reservation shows blocked card
    resp = client.get(f"/payment/{b.id}")
    assert resp.status_code == 200
    assert b"NO VALID DRONE RESERVATION" in resp.data
    assert b'id="btnPayNow"' not in resp.data

    # 12: Direct POST payment without valid reservation is blocked
    post_resp = client.post(f"/payment/{b.id}/process", json={"payment_method": "SIMULATED_UPI"})
    assert post_resp.status_code == 400
    assert post_resp.get_json()["status"] == "blocked"
    assert db.session.get(DroneBooking, b.id).status == BookingStatus.CONFIRMED.value


def test_13_to_15_valid_checkout_success_and_failed_retry_no_dup(client, app):
    u = _mk_user("g13@hosp.org")
    _mk_drone("G13-OK")
    q = _search(u.id)["available_drones"][0]["quote_id"]
    b = DroneAvailabilityService.confirm_and_lock_booking(q, u.id)

    _login(client, u.email)
    # 13: Valid reservation -> checkout accessible with payment controls
    get_resp = client.get(f"/payment/{b.id}")
    assert get_resp.status_code == 200
    assert b'id="btnPayNow"' in get_resp.data

    # 15: Failed payment -> retry reuses transaction (zero duplicate rows!)
    r_fail = client.post(f"/payment/{b.id}/process", json={"payment_method": "SIMULATED_CARD", "simulate_failure": True})
    assert r_fail.status_code == 200
    assert r_fail.get_json()["status"] == "failed"
    assert PaymentTransaction.query.filter_by(booking_id=b.id).count() == 1

    # 14: Retry succeeds -> booking PAID, still only 1 payment transaction row!
    r_ok = client.post(f"/payment/{b.id}/process", json={"payment_method": "SIMULATED_UPI"})
    assert r_ok.status_code == 200
    assert r_ok.get_json()["status"] == "success"
    assert PaymentTransaction.query.filter_by(booking_id=b.id).count() == 1
    assert db.session.get(DroneBooking, b.id).status == BookingStatus.PAID.value


def test_16_expired_reservation_blocks_payment(client, app):
    u = _mk_user("g16@hosp.org")
    _mk_drone("G16-EXP")
    q_id = _search(u.id)["available_drones"][0]["quote_id"]
    b = DroneAvailabilityService.confirm_and_lock_booking(q_id, u.id)
    quote = db.session.get(DroneQuote, q_id)
    quote.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.session.commit()

    _login(client, u.email)
    get_resp = client.get(f"/payment/{b.id}")
    assert b"NO VALID DRONE RESERVATION" in get_resp.data
    assert b"expired" in get_resp.data.lower()
    post_resp = client.post(f"/payment/{b.id}/process", json={"payment_method": "SIMULATED_UPI"})
    assert post_resp.status_code == 400


def test_17_cross_requester_booking_and_payment_blocked(client, app):
    u1 = _mk_user("g17a@hosp.org")
    u2 = _mk_user("g17b@hosp.org")
    _mk_drone("G17-OK")
    q = _search(u1.id)["available_drones"][0]["quote_id"]
    b = DroneAvailabilityService.confirm_and_lock_booking(q, u1.id)

    _login(client, u2.email)
    assert client.get(f"/booking/{b.id}").status_code == 403
    assert client.get(f"/payment/{b.id}").status_code == 403
    assert client.post(f"/payment/{b.id}/process", json={"payment_method": "SIMULATED_UPI"}).status_code == 403


def test_18_dev_readonly_session_cannot_bypass_booking_or_payment(client, app):
    u = _mk_user("g18@hosp.org")
    _mk_drone("G18-OK")
    q = _search(u.id)["available_drones"][0]["quote_id"]
    b = DroneAvailabilityService.confirm_and_lock_booking(q, u.id)

    # Simulate a temporary developer dev session via real session keys
    with client.session_transaction() as sess:
        sess["is_dev_session"] = True
        sess["dev_role"] = "DEVELOPER"
        sess["user_id"] = -1
        sess["user_email"] = "dev@local.invalid"
        sess["user_role"] = "DEVELOPER"
        sess["user_full_name"] = "Local Developer"

    c_resp = client.post("/booking/confirm", json={"quote_id": q})
    assert c_resp.status_code in (401, 403)
    p_resp = client.post(f"/payment/{b.id}/process", json={"payment_method": "SIMULATED_UPI"})
    assert p_resp.status_code in (401, 403)
    get_resp = client.get(f"/payment/{b.id}")
    if get_resp.status_code == 200:
        assert b'id="btnPayNow"' not in get_resp.data
