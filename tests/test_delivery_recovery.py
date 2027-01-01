"""Tests for Failed Delivery Recovery, Failure Diagnosis, Retry Limits & Auditable History."""

from datetime import datetime, timezone

import pytest

from app import create_app
from app.extensions import db
from app.models.delivery_request import DeliveryRequest, EmergencyType, RequestPriority, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.request_activity import RequestActivity
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.user import User, UserRole
from app.models.weather_snapshot import WeatherDataSource, WeatherSnapshot
from app.services.csv_storage_service import CsvStorageService


def _login(client, email, password="Pass123456!"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


def _make_req(owner_id, plat=17.74227, plon=83.33569, dlat=17.72210, dlon=83.28970, weight=1.5, status="FAILED", prio="HIGH"):
    r = DeliveryRequest(
        requester_id=owner_id,
        emergency_type=EmergencyType.BLOOD_SUPPLY.value,
        pickup_latitude=plat,
        pickup_longitude=plon,
        destination_latitude=dlat,
        destination_longitude=dlon,
        payload_weight_kg=weight,
        priority=prio,
        description="Recovery test delivery",
    )
    r.status = status
    db.session.add(r)
    db.session.flush()
    return r


def _make_valid_route(req_id):
    rt = Route(req_id, "SAVED_CORRIDOR", 5.2, 5.2, 42.0, 1.0, FeasibilityStatus.FEASIBLE.value)
    db.session.add(rt)
    db.session.flush()
    db.session.add_all([
        RouteWaypoint(rt.id, 0, 17.74227, 83.33569, 50.0),
        RouteWaypoint(rt.id, 1, 17.72210, 83.28970, 50.0),
    ])
    db.session.flush()
    return rt


@pytest.fixture
def rec_users(app):
    admin = User("Rec Admin", "recadmin@example.org", "Pass123456!", UserRole.ADMIN.value)
    op = User("Rec Op", "recop@example.org", "Pass123456!", UserRole.OPERATOR.value)
    req1 = User("Rec Req1", "recreq1@example.org", "Pass123456!", UserRole.REQUESTER.value)
    req2 = User("Rec Req2", "recreq2@example.org", "Pass123456!", UserRole.REQUESTER.value)
    db.session.add_all([admin, op, req1, req2])
    db.session.commit()
    return {"admin": admin, "op": op, "req1": req1, "req2": req2}


def test_recover_with_valid_route_and_preserve_history_never_delivered(client, rec_users):
    """Failed delivery with valid route reassigns available drone, logs immutable history, never sets DELIVERED."""
    d_good = Drone("REC-UAV-1", "SkyGood", 5.0, 900.0, 860.0, 60.0, DroneStatus.AVAILABLE.value)
    d_maint = Drone("REC-UAV-M", "SkyBroken", 5.0, 900.0, 860.0, 60.0, DroneStatus.MAINTENANCE.value)
    db.session.add_all([d_good, d_maint])
    db.session.flush()

    r = _make_req(rec_users["req1"].id)
    rt = _make_valid_route(r.id)
    old_asgn = DroneAssignment(r.id, d_maint.id, rt.id, status=AssignmentStatus.FAILED.value)
    db.session.add(old_asgn)
    db.session.commit()

    _login(client, "recadmin@example.org")
    prev = client.post("/analytics/api/deliveries/recovery/preview", json={}).get_json()["preview"]
    assert prev["summary"]["total_failed"] == 1
    item = prev["items"][0]
    assert item["failure_category"] == "DRONE_UNAVAILABLE_OR_MAINTENANCE"
    assert item["is_eligible"] is True

    rep = client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_all"}).get_json()["report"]
    assert rep["summary"]["recovered"] == 1
    db.session.refresh(r)
    assert r.status == RequestStatus.ASSIGNED.value  # NOT DELIVERED!

    # History preserves original failure, retry, reassignment, and recovery
    hist = client.get(f"/analytics/api/deliveries/{r.id}/recovery-history").get_json()["history"]
    actions = [h["action"] for h in hist]
    assert "RECOVERY_FAILURE_RECORDED" in actions
    assert "RECOVERY_RETRY_STARTED" in actions
    assert "RECOVERY_DRONE_ASSIGNED" in actions
    assert "RECOVERY_RECOVERED" in actions

    # Detail page renders recovery history cleanly
    detail_html = client.get(f"/requests/{r.id}").get_data(as_text=True)
    assert "Recovery &amp; Retry History" in detail_html
    assert "RECOVERY_FAILURE_RECORDED" in detail_html

    # Repeating recovery skips cleanly (zero duplicate assignments)
    rep2 = client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_all"}).get_json()["report"]
    assert rep2["summary"]["recovered"] == 0
    assert DroneAssignment.query.filter_by(delivery_request_id=r.id, status=AssignmentStatus.ACTIVE.value).count() == 1


def test_recover_missing_route_regenerates_route_and_assigns(client, rec_users):
    """Failed delivery without route regenerates a feasible corridor and assigns an available drone."""
    d_good = Drone("REC-UAV-RT", "SkyRoute", 5.0, 900.0, 860.0, 60.0, DroneStatus.AVAILABLE.value)
    db.session.add(d_good)
    r = _make_req(rec_users["req1"].id)
    db.session.commit()

    _login(client, "recop@example.org")
    prev = client.post("/analytics/api/deliveries/recovery/preview", json={}).get_json()["preview"]
    assert prev["items"][0]["failure_category"] == "INVALID_OR_MISSING_ROUTE"

    rep = client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_selected", "request_ids": [r.id]}).get_json()["report"]
    assert rep["summary"]["recovered"] == 1
    assert Route.query.filter_by(delivery_request_id=r.id).count() == 1
    db.session.refresh(r)
    assert r.status == RequestStatus.ASSIGNED.value


def test_diagnosis_battery_no_drone_weather_and_validation(client, rec_users):
    """Diagnoses insufficient battery, no available drone, weather restriction, and invalid coords accurately."""
    r_batt = _make_req(rec_users["req1"].id)
    _make_valid_route(r_batt.id)

    r_wx = _make_req(rec_users["req1"].id)
    _make_valid_route(r_wx.id)
    db.session.add(WeatherSnapshot(
        delivery_request_id=r_wx.id,
        wind_speed=15.0,  # > 12.0 m/s threshold!
        precipitation=2.0,
        visibility=4.0,
        weather_summary="Gale wind warning",
        simulated_or_live=WeatherDataSource.SIMULATED.value,
    ))

    r_val = _make_req(rec_users["req1"].id, plat=17.70, plon=83.30, dlat=17.70002, dlon=83.30002)

    # Only a low-battery drone exists
    d_low = Drone("REC-LOW", "SkyLow", 5.0, 900.0, 50.0, 60.0, DroneStatus.AVAILABLE.value)
    db.session.add(d_low)
    db.session.commit()

    _login(client, "recadmin@example.org")
    prev = client.post("/analytics/api/deliveries/recovery/preview", json={}).get_json()["preview"]
    by_id = {i["id"]: i for i in prev["items"]}
    assert by_id[r_batt.id]["failure_category"] == "INSUFFICIENT_BATTERY"
    assert by_id[r_wx.id]["failure_category"] == "WEATHER_RESTRICTION"
    assert by_id[r_val.id]["failure_category"] == "DELIVERY_VALIDATION_FAILURE"
    assert by_id[r_val.id]["requires_manual_intervention"] is True

    # Recover all: battery -> WAITING_FOR_DRONE, weather -> WAITING_FOR_DRONE, bad coords -> MANUAL_INTERVENTION
    rep = client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_all"}).get_json()["report"]
    assert rep["summary"]["waiting_for_drone"] == 2
    assert rep["summary"]["manual_intervention"] == 1
    assert DroneAssignment.query.filter_by(status=AssignmentStatus.ACTIVE.value).count() == 0


def test_retry_limit_enforcement_requires_manual_intervention(client, rec_users):
    """After 3 retries (default limit), further recovery attempts stop and require manual intervention."""
    r = _make_req(rec_users["req1"].id)
    _make_valid_route(r.id)
    for attempt in range(1, 4):
        db.session.add(RequestActivity(
            delivery_request_id=r.id,
            from_status="FAILED",
            to_status="FAILED",
            action="RECOVERY_RETRY_STARTED",
            actor_role="ADMIN",
            reason=f"Prior retry #{attempt}",
            metadata={"attempt": attempt},
        ))
    db.session.commit()

    _login(client, "recadmin@example.org")
    rep = client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_selected", "request_ids": [r.id]}).get_json()["report"]
    assert rep["summary"]["manual_intervention"] == 1
    assert rep["items"][0]["outcome"] == "MANUAL_INTERVENTION"


def test_recovery_rbac_requester_isolation_and_csv_export(client, rec_users, monkeypatch):
    """Requesters are isolated and blocked (403) from recovery execute; developers blocked from mutate; CSV export works."""
    r1 = _make_req(rec_users["req1"].id)
    r2 = _make_req(rec_users["req2"].id)
    db.session.commit()

    _login(client, "recreq1@example.org")
    assert client.post("/analytics/api/deliveries/recovery/preview", json={}).status_code == 403
    assert client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_all"}).status_code == 403
    assert client.get(f"/analytics/api/deliveries/{r1.id}/recovery-history").status_code == 200
    assert client.get(f"/analytics/api/deliveries/{r2.id}/recovery-history").status_code == 403
    assert client.get("/analytics/api/deliveries/recovery/summary").get_json()["summary"]["total_failed"] == 1

    csv_resp = client.get("/analytics/export/recovery-report.csv")
    assert csv_resp.status_code == 200
    text = csv_resp.get_data(as_text=True)
    assert f"{r1.id}," in text
    assert f"{r2.id}," not in text

    # Developer read-only diagnostic check
    client.post("/logout")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_EMAIL", "recdev@local.invalid")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_PASSWORD", "RecDevPass!99")
    assert client.post(
        "/login/dev",
        data={"dev_role": "DEVELOPER", "dev_email": "recdev@local.invalid", "dev_password": "RecDevPass!99"},
    ).status_code == 302
    assert client.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_all"}).status_code == 403
    assert "dr-btn-open-recovery" not in client.get("/analytics/deliveries").get_data(as_text=True)


def test_recovery_csv_storage_persistence(monkeypatch, tmp_path, app):
    """Recovery persists routes, waypoints, assignments, and request_activities cleanly under STORAGE_BACKEND=csv."""
    csv_dir = tmp_path / "rec_csv"
    svc = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)
    for name in svc.table_names:
        svc.ensure_table_file(name)

    admin = User("CSV Rec Admin", "csvrec@example.org", "CsvPass2026!", UserRole.ADMIN.value)
    svc.insert_record("users", {
        "id": 1, "full_name": admin.full_name, "email": admin.email,
        "password_hash": admin.password_hash, "role": admin.role, "is_active": True,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("drones", {
        "id": 1, "drone_code": "CSV-REC-01", "model_name": "AeroCSV Rec",
        "maximum_payload_kg": 5.0, "battery_capacity_wh": 900.0,
        "current_battery_wh": 880.0, "cruise_speed_kmh": 60.0,
        "status": DroneStatus.AVAILABLE.value, "is_decommissioned": False,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("delivery_requests", {
        "id": 1, "request_reference": "REQ-REC-CSV-1", "requester_id": 1,
        "emergency_type": EmergencyType.BLOOD_SUPPLY.value,
        "pickup_latitude": 17.74227, "pickup_longitude": 83.33569,
        "destination_latitude": 17.72210, "destination_longitude": 83.28970,
        "payload_weight_kg": 1.0, "delivery_direction": "SEND",
        "priority": RequestPriority.HIGH.value, "status": "FAILED",
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("STORAGE_BACKEND", "csv")
    monkeypatch.setenv("CSV_STORAGE_DIR", str(csv_dir))

    csv_app = create_app("development")
    csv_app.config["WTF_CSRF_ENABLED"] = False
    c = csv_app.test_client()
    assert c.post("/login", data={"email": "csvrec@example.org", "password": "CsvPass2026!"}).status_code == 302

    rep = c.post("/analytics/api/deliveries/recovery/execute", json={"action": "recover_all"}).get_json()["report"]
    assert rep["summary"]["recovered"] == 1
    assert len(svc.read_records("routes")) == 1
    assert len(svc.read_records("route_waypoints")) >= 2
    assert len(svc.read_records("drone_assignments")) == 1
    assert len(svc.read_records("request_activities")) >= 4
    assert svc.get_record("delivery_requests", 1)["status"] == RequestStatus.ASSIGNED.value
