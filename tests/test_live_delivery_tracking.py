"""Tests for Live Drone Flying Simulation on /analytics/deliveries."""

from datetime import datetime, timezone

import pytest

from app import create_app
from app.extensions import db
from app.models.delivery_request import DeliveryRequest, EmergencyType, RequestPriority, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.user import User, UserRole
from app.services.csv_storage_service import CsvStorageService


@pytest.fixture
def tracking_dataset(app):
    """Create isolated users, drone, multi-waypoint route, assigned and unassigned deliveries."""
    req1 = User("Tracker Req 1", "treq1@example.org", "Pass123456!", UserRole.REQUESTER.value)
    req2 = User("Tracker Req 2", "treq2@example.org", "Pass123456!", UserRole.REQUESTER.value)
    admin = User("Tracker Admin", "tadmin@example.org", "Pass123456!", UserRole.ADMIN.value)
    op = User("Tracker Operator", "top@example.org", "Pass123456!", UserRole.OPERATOR.value)
    db.session.add_all([req1, req2, admin, op])
    db.session.flush()

    drone = Drone(
        drone_code="DRN-SIM-01",
        model_name="SkyHawk X9",
        maximum_payload_kg=5.0,
        battery_capacity_wh=900.0,
        current_battery_wh=810.0,
        cruise_speed_kmh=72.0,
        status=DroneStatus.IN_TRANSIT.value,
    )
    db.session.add(drone)
    db.session.flush()

    # Delivery 1: Assigned with 4 real ordered waypoints (even with stored distance=0.0!)
    d1 = DeliveryRequest(
        requester_id=req1.id,
        emergency_type=EmergencyType.BLOOD_SUPPLY.value,
        pickup_latitude=12.9716,
        pickup_longitude=77.5946,
        destination_latitude=12.9352,
        destination_longitude=77.6245,
        payload_weight_kg=1.5,
        priority=RequestPriority.CRITICAL.value,
        description="Assigned multi-waypoint blood kit",
    )
    d1.status = RequestStatus.IN_TRANSIT.value
    # Delivery 2: Owned by req2, no assignment, no route
    d2 = DeliveryRequest(
        requester_id=req2.id,
        emergency_type=EmergencyType.EMERGENCY_MEDICINE.value,
        pickup_latitude=12.9500,
        pickup_longitude=77.5800,
        destination_latitude=12.9800,
        destination_longitude=77.6100,
        payload_weight_kg=0.8,
        priority=RequestPriority.HIGH.value,
        description="Unassigned no-route request",
    )
    # Delivery 3: Assigned but only 1 waypoint (invalid route)
    d3 = DeliveryRequest(
        requester_id=req1.id,
        emergency_type=EmergencyType.SURGICAL_KIT.value,
        pickup_latitude=12.9600,
        pickup_longitude=77.5900,
        destination_latitude=12.9900,
        destination_longitude=77.6200,
        payload_weight_kg=2.0,
        priority=RequestPriority.MEDIUM.value,
        description="Single waypoint invalid route",
    )
    db.session.add_all([d1, d2, d3])
    db.session.flush()

    r1 = Route(
        delivery_request_id=d1.id,
        algorithm_name="WEIGHTED_MULTI_OBJECTIVE",
        estimated_distance_km=0.0,  # Verify backend computes true Haversine from waypoints!
        estimated_duration_minutes=0.0,
        estimated_energy_wh=55.0,
        feasibility_status=FeasibilityStatus.FEASIBLE.value,
    )
    r3 = Route(
        delivery_request_id=d3.id,
        algorithm_name="INVALID_SHORT",
        estimated_distance_km=0.0,
        estimated_duration_minutes=0.0,
        estimated_energy_wh=10.0,
        feasibility_status=FeasibilityStatus.FEASIBLE.value,
    )
    db.session.add_all([r1, r3])
    db.session.flush()

    # Insert waypoints out of sequence to ensure ordering by sequence_number works
    wps = [
        RouteWaypoint(r1.id, 3, 12.9352, 77.6245, 45.0),
        RouteWaypoint(r1.id, 1, 12.9605, 77.6060, 70.0),
        RouteWaypoint(r1.id, 0, 12.9716, 77.5946, 50.0),
        RouteWaypoint(r1.id, 2, 12.9480, 77.6150, 68.0),
        RouteWaypoint(r3.id, 0, 12.9600, 77.5900, 50.0),
    ]
    db.session.add_all(wps)

    asgn1 = DroneAssignment(d1.id, drone.id, r1.id, status=AssignmentStatus.ACTIVE.value)
    asgn3 = DroneAssignment(d3.id, drone.id, r3.id, status=AssignmentStatus.ACTIVE.value)
    db.session.add_all([asgn1, asgn3])
    db.session.commit()

    return {
        "req1": req1, "req2": req2, "admin": admin, "op": op,
        "drone": drone, "d1": d1, "d2": d2, "d3": d3,
        "r1": r1, "asgn1": asgn1,
    }


def _login(client, email, password="Pass123456!"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


def test_delivery_monitor_renders_live_tracker_studio(client, tracking_dataset):
    """Track Deliveries renders interactive map, controls, telemetry panel, 7-stage timeline, and table."""
    _login(client, "tadmin@example.org")
    resp = client.get("/analytics/deliveries")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    for required in (
        "id=\"live-tracking-map\"",
        "id=\"lt-delivery-select\"",
        "id=\"lt-start-battery-slider\"",
        "Start Simulation",
        "Pause",
        "Resume",
        "Restart",
        "Follow Drone: OFF",
        "Show Full Route: ON",
        "Waypoints: ON",
        "Corridor: ON",
        "Fit",
        "data-speed=\"1\"",
        "data-speed=\"2\"",
        "data-speed=\"5\"",
        "Booking confirmed",
        "Drone assigned",
        "Pre-flight checks",
        "Takeoff",
        "Ascending",
        "Cruise",
        "Waypoint navigation",
        "Destination approach",
        "Landing",
        "Simulated arrival",
        "Route Waypoints",
        "Weather &amp; Flight Safety",
        "Safety &amp; Simulation Alerts",
        "SIMULATED",
        "Track Live",
        "Export Filtered CSV",
        "live_delivery_tracker.js",
        "live_tracker.css",
    ):
        assert required in html, f"Missing expected UI element: {required}"
    # Admin is NOT developer -> developer-only deviation button must be hidden
    assert "lt-btn-deviation" not in html


def test_tracking_api_returns_ordered_waypoints_and_true_haversine_distance(client, tracking_dataset):
    """Tracking API returns waypoints in sequence_number order, drone speed, and non-zero Haversine distance."""
    d1 = tracking_dataset["d1"]
    _login(client, "tadmin@example.org")

    resp = client.get(f"/analytics/api/deliveries/{d1.id}/tracking")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True

    t = data["tracking"]
    assert t["read_only_simulation"] is True
    assert t["has_valid_route"] is True
    assert t["can_simulate"] is True
    assert t["trackable_status"] == "READY"
    assert t["drone"]["drone_code"] == "DRN-SIM-01"
    assert t["drone"]["model_name"] == "SkyHawk X9"
    assert t["drone"]["cruise_speed_kmh"] == 72.0

    wps = t["route"]["waypoints"]
    assert [w["sequence_number"] for w in wps] == [0, 1, 2, 3]
    assert t["route"]["route_distance_km"] > 4.0  # ~5.18 km even though stored estimated_distance_km=0.0
    assert t["route"]["estimated_duration_min"] > 3.0

    # Weather field reuses WeatherService honestly (no live observation fabricated)
    assert "weather" in t
    assert t["weather"]["has_saved_snapshot"] is False
    assert t["weather"]["is_simulated"] is True
    assert t["weather"]["safety_status"] in ("SAFE", "CAUTION", "HAZARD")
    assert t["weather"]["max_wind_threshold_mps"] == 12.0
    assert t["is_developer"] is False

    # Strictly read-only: delivery and assignment statuses unchanged
    db.session.refresh(d1)
    assert d1.status == RequestStatus.IN_TRANSIT.value
    assert tracking_dataset["asgn1"].status == AssignmentStatus.ACTIVE.value


def test_tracking_weather_snapshot_and_developer_deviation_visibility(client, tracking_dataset, monkeypatch):
    """Saved WeatherSnapshot is reused honestly and developer-only deviation button appears only for DEVELOPER."""
    from app.models.weather_snapshot import WeatherSnapshot, WeatherDataSource

    d1 = tracking_dataset["d1"]
    snap = WeatherSnapshot(
        delivery_request_id=d1.id,
        wind_speed=13.5,  # Above 12.0 m/s threshold -> HAZARD
        precipitation=1.0,
        visibility=6.0,
        weather_summary="Strong crosswind test snapshot",
        simulated_or_live=WeatherDataSource.SIMULATED.value,
    )
    db.session.add(snap)
    db.session.commit()

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_EMAIL", "devtrack@local.invalid")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_PASSWORD", "DevTrackPass!99")

    # Developer sees deviation button and hazard weather snapshot
    assert client.post(
        "/login/dev",
        data={
            "dev_role": "DEVELOPER",
            "dev_email": "devtrack@local.invalid",
            "dev_password": "DevTrackPass!99",
        },
        follow_redirects=False,
    ).status_code == 302

    html = client.get("/analytics/deliveries").get_data(as_text=True)
    assert "lt-btn-deviation" in html
    assert "Test Deviation" in html

    api = client.get(f"/analytics/api/deliveries/{d1.id}/tracking").get_json()["tracking"]
    assert api["is_developer"] is True
    assert api["weather"]["has_saved_snapshot"] is True
    assert api["weather"]["wind_speed_mps"] == 13.5
    assert api["weather"]["safety_status"] == "HAZARD"
    assert api["weather"]["summary"] == "Strong crosswind test snapshot"


def test_tracking_api_handles_missing_assignment_and_invalid_route(client, tracking_dataset):
    """Missing assignments/routes and single-waypoint routes fail gracefully without fabricating coordinates."""
    _login(client, "top@example.org")

    r_missing = client.get(f"/analytics/api/deliveries/{tracking_dataset['d2'].id}/tracking")
    assert r_missing.status_code == 200
    t2 = r_missing.get_json()["tracking"]
    assert t2["has_valid_route"] is False
    assert t2["can_simulate"] is False
    assert t2["trackable_status"] == "NO_ASSIGNMENT_OR_ROUTE"

    r_invalid = client.get(f"/analytics/api/deliveries/{tracking_dataset['d3'].id}/tracking")
    assert r_invalid.status_code == 200
    t3 = r_invalid.get_json()["tracking"]
    assert t3["has_valid_route"] is False
    assert t3["can_simulate"] is False
    assert t3["trackable_status"] == "INVALID_ROUTE"

    assert client.get("/analytics/api/deliveries/999999/tracking").status_code == 404


def test_tracking_api_enforces_rbac_and_authentication(client, tracking_dataset):
    """Unauthenticated users redirect; requesters cannot track another user's delivery."""
    d1 = tracking_dataset["d1"]
    d2 = tracking_dataset["d2"]

    unauth = client.get(f"/analytics/api/deliveries/{d1.id}/tracking", follow_redirects=False)
    assert unauth.status_code == 302
    assert "/login" in unauth.headers["Location"]

    _login(client, "treq1@example.org")
    assert client.get(f"/analytics/api/deliveries/{d1.id}/tracking").status_code == 200
    assert client.get(f"/analytics/api/deliveries/{d2.id}/tracking").status_code == 403


def test_tracking_api_works_with_csv_storage_backend(monkeypatch, tmp_path, app):
    """Live tracking endpoint works cleanly under STORAGE_BACKEND=csv without touching real CSV files."""
    csv_dir = tmp_path / "track_csv"
    svc = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)
    for name in svc.table_names:
        svc.ensure_table_file(name)

    admin = User("CSV Track Admin", "csvtadm@example.org", "CsvPass2026!", UserRole.ADMIN.value)
    svc.insert_record("users", {
        "id": 1, "full_name": admin.full_name, "email": admin.email,
        "password_hash": admin.password_hash, "role": admin.role, "is_active": True,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("drones", {
        "id": 1, "drone_code": "DRN-CSV-TRACK", "model_name": "AeroCSV",
        "maximum_payload_kg": 4.0, "battery_capacity_wh": 800.0,
        "current_battery_wh": 760.0, "cruise_speed_kmh": 60.0,
        "status": DroneStatus.IN_TRANSIT.value, "is_decommissioned": False,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("delivery_requests", {
        "id": 1, "request_reference": "REQ-CSV-01", "requester_id": 1,
        "emergency_type": EmergencyType.BLOOD_SUPPLY.value,
        "pickup_latitude": 12.9716, "pickup_longitude": 77.5946,
        "destination_latitude": 12.9900, "destination_longitude": 77.6200,
        "payload_weight_kg": 1.0, "delivery_direction": "SEND",
        "priority": RequestPriority.HIGH.value, "status": RequestStatus.IN_TRANSIT.value,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("routes", {
        "id": 1, "delivery_request_id": 1, "algorithm_name": "CSV_OPT",
        "estimated_distance_km": 3.4, "estimated_duration_minutes": 3.4,
        "estimated_energy_wh": 30.0, "route_score": 1.0,
        "feasibility_status": FeasibilityStatus.FEASIBLE.value,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    for seq, (lat, lon) in enumerate([(12.9716, 77.5946), (12.9810, 77.6070), (12.9900, 77.6200)]):
        svc.insert_record("route_waypoints", {
            "id": seq + 1, "route_id": 1, "sequence_number": seq,
            "latitude": lat, "longitude": lon, "altitude_m": 55.0,
        })
    svc.insert_record("drone_assignments", {
        "id": 1, "delivery_request_id": 1, "drone_id": 1, "route_id": 1,
        "status": AssignmentStatus.ACTIVE.value,
        "assigned_at": datetime(2026, 12, 1, 9, 5, tzinfo=timezone.utc),
    })

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("STORAGE_BACKEND", "csv")
    monkeypatch.setenv("CSV_STORAGE_DIR", str(csv_dir))

    csv_app = create_app("development")
    csv_app.config["WTF_CSRF_ENABLED"] = False
    c = csv_app.test_client()
    assert c.post("/login", data={"email": "csvtadm@example.org", "password": "CsvPass2026!"}).status_code == 302
    res = c.get("/analytics/api/deliveries/1/tracking")
    assert res.status_code == 200
    t = res.get_json()["tracking"]
    assert t["can_simulate"] is True
    assert t["drone"]["drone_code"] == "DRN-CSV-TRACK"
    assert len(t["route"]["waypoints"]) == 3
    assert t["route"]["route_distance_km"] > 3.0
