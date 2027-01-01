"""Tests for Delivery Management, Status Organization & Safe Bulk Processing."""

from datetime import datetime, timezone

import pytest

from app import create_app
from app.extensions import db
from app.models.delivery_request import DeliveryRequest, EmergencyType, RequestPriority, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.simulation_run import SimulationRun, SimulationStatus
from app.models.user import User, UserRole
from app.services.csv_storage_service import CsvStorageService
from app.services.delivery_management_service import (
    DeliveryManagementService,
    classify_operational_status,
)


def _login(client, email, password="Pass123456!"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


@pytest.fixture
def mgmt_dataset(app):
    admin = User("DM Admin", "dmadmin@example.org", "Pass123456!", UserRole.ADMIN.value)
    op = User("DM Operator", "dmop@example.org", "Pass123456!", UserRole.OPERATOR.value)
    req1 = User("DM Req1", "dmreq1@example.org", "Pass123456!", UserRole.REQUESTER.value)
    req2 = User("DM Req2", "dmreq2@example.org", "Pass123456!", UserRole.REQUESTER.value)
    db.session.add_all([admin, op, req1, req2])
    db.session.flush()

    # Only 1 available drone (max 4.0 kg, good battery) + 1 low-battery drone
    d_ok = Drone("DM-UAV-01", "AeroPro 4", 4.0, 900.0, 880.0, 60.0, DroneStatus.AVAILABLE.value)
    d_low = Drone("DM-UAV-LOW", "AeroTiny", 2.0, 800.0, 60.0, 55.0, DroneStatus.AVAILABLE.value)
    db.session.add_all([d_ok, d_low])
    db.session.flush()

    def make_req(owner, plat, plon, dlat, dlon, weight, status, prio=RequestPriority.HIGH.value, desc="test"):
        r = DeliveryRequest(
            requester_id=owner.id,
            emergency_type=EmergencyType.BLOOD_SUPPLY.value,
            pickup_latitude=plat,
            pickup_longitude=plon,
            destination_latitude=dlat,
            destination_longitude=dlon,
            payload_weight_kg=weight,
            priority=prio,
            description=desc,
        )
        r.status = status
        db.session.add(r)
        db.session.flush()
        return r

    # 1. Eligible PENDING CRITICAL (should get route + drone DM-UAV-01)
    r_crit = make_req(req1, 17.74227, 83.33569, 17.71238, 83.30300, 1.5, RequestStatus.PENDING.value, RequestPriority.CRITICAL.value, "Critical Vizag")
    # 2. Eligible PENDING HIGH (after DM-UAV-01 taken, only low-batt left -> WAITING_FOR_DRONE!)
    r_wait = make_req(req1, 17.74000, 83.33000, 17.72000, 83.29000, 3.0, RequestStatus.PENDING.value, RequestPriority.HIGH.value, "Waits for drone")
    # 3. Invalid/too-close coords (~3 m apart < 50 m safety minimum -> FAILED in partial batch!)
    r_bad = make_req(req1, 17.70000, 83.30000, 17.70002, 83.30002, 1.0, RequestStatus.PENDING.value, RequestPriority.LOW.value, "Bad coords")
    # 4. Already DELIVERED (historical — must remain untouched!)
    r_done = make_req(req2, 12.9716, 77.5946, 12.9900, 77.6200, 1.0, RequestStatus.DELIVERED.value, RequestPriority.MEDIUM.value, "Done historical")
    # 5. UNDER_REVIEW request belonging to req2
    r_rev = make_req(req2, 17.74227, 83.33569, 17.72210, 83.28970, 1.0, RequestStatus.UNDER_REVIEW.value, RequestPriority.MEDIUM.value, "Under review")
    # 6. CANCELLED request
    r_can = make_req(req1, 17.74227, 83.33569, 17.72210, 83.28970, 1.0, RequestStatus.CANCELLED.value, RequestPriority.LOW.value, "Cancelled order")
    # 7. IN_TRANSIT request
    r_tr = make_req(req1, 17.74227, 83.33569, 17.72210, 83.28970, 1.0, RequestStatus.IN_TRANSIT.value, RequestPriority.HIGH.value, "In transit order")

    # Add a valid saved route to r_done so simulation separation can also be checked
    rt_tr = Route(r_tr.id, "EXISTING_CORRIDOR", 5.0, 5.0, 40.0, 1.0, FeasibilityStatus.FEASIBLE.value)
    db.session.add(rt_tr)
    db.session.flush()
    db.session.add_all([
        RouteWaypoint(rt_tr.id, 0, 17.74227, 83.33569, 50.0),
        RouteWaypoint(rt_tr.id, 1, 17.72210, 83.28970, 50.0),
    ])
    db.session.commit()

    return {
        "admin": admin, "op": op, "req1": req1, "req2": req2,
        "d_ok": d_ok, "d_low": d_low,
        "r_crit": r_crit, "r_wait": r_wait, "r_bad": r_bad,
        "r_done": r_done, "r_rev": r_rev, "r_can": r_can, "r_tr": r_tr,
    }


def test_operational_status_classification_all_eight():
    """Centralized mapper classifies all 8 statuses cleanly and never maps sim arrival to DELIVERED."""
    assert classify_operational_status("DELIVERED") == "DELIVERED"
    assert classify_operational_status("IN_TRANSIT") == "IN_TRANSIT"
    assert classify_operational_status("ARRIVED") == "IN_TRANSIT"  # Not confirmed DELIVERED!
    assert classify_operational_status("ASSIGNED", has_active_assignment=True) == "DRONE_ASSIGNED"
    assert classify_operational_status("ROUTE_CALCULATED", has_valid_route=True) == "WAITING_FOR_DRONE"
    assert classify_operational_status("APPROVED") == "WAITING_FOR_DRONE"
    assert classify_operational_status("PENDING") == "PENDING"
    assert classify_operational_status("UNDER_REVIEW") == "UNDER_REVIEW"
    assert classify_operational_status("CANCELLED") == "CANCELLED"
    assert classify_operational_status("REJECTED") == "CANCELLED"
    assert classify_operational_status("FAILED") == "FAILED"
    assert classify_operational_status("PENDING", assignment_status="FAILED") == "FAILED"


def test_dashboard_summary_counts_and_ui_cards(client, mgmt_dataset):
    """Dashboard cards and API summary return exact role-scoped counts."""
    _login(client, "dmadmin@example.org")
    summary = client.get("/analytics/api/deliveries/management-summary").get_json()["summary"]
    assert summary["TOTAL"] == 7
    assert summary["DELIVERED"] == 1
    assert summary["IN_TRANSIT"] == 1
    assert summary["PENDING"] == 3
    assert summary["UNDER_REVIEW"] == 1
    assert summary["CANCELLED"] == 1

    html = client.get("/analytics/deliveries").get_data(as_text=True)
    for label in (
        "Total Deliveries", "Delivered", "In Transit", "Drone Assigned",
        "Waiting for Drone", "Pending", "Under Review", "Cancelled", "Failed",
        "Process All Deliveries", "delivery_management.js",
    ):
        assert label in html

    # Filter card works
    filtered_html = client.get("/analytics/deliveries?op_status=DELIVERED").get_data(as_text=True)
    assert "1 matching" in filtered_html


def test_bulk_preview_and_process_all_idempotent_with_partial_failures(client, mgmt_dataset):
    """Bulk processing assigns best drone, waits when none fit, isolates bad coords, preserves history, and is idempotent."""
    _login(client, "dmadmin@example.org")

    prev = client.post("/analytics/api/deliveries/bulk/preview", json={}).get_json()["preview"]
    assert prev["summary"]["total_evaluated"] == 7
    assert prev["summary"]["total_eligible"] == 3  # r_crit, r_wait, r_rev (r_bad excluded by invalid coords)
    assert prev["summary"]["available_drones"] == 2

    res = client.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).get_json()["report"]
    s = res["summary"]
    assert s["successful"] == 1  # r_crit gets DM-UAV-01
    assert s["waiting_for_drone"] >= 2  # r_wait & r_rev routed & waiting for free suitable drone
    assert s["failed"] == 1  # r_bad identical coords
    assert s["skipped"] == 3  # r_done, r_can, r_tr untouched

    db.session.refresh(mgmt_dataset["r_crit"])
    db.session.refresh(mgmt_dataset["r_wait"])
    db.session.refresh(mgmt_dataset["r_done"])
    db.session.refresh(mgmt_dataset["r_can"])
    assert mgmt_dataset["r_crit"].status == RequestStatus.ASSIGNED.value
    assert mgmt_dataset["r_wait"].status == RequestStatus.ROUTE_CALCULATED.value
    assert mgmt_dataset["r_done"].status == RequestStatus.DELIVERED.value
    assert mgmt_dataset["r_can"].status == RequestStatus.CANCELLED.value

    # Exactly 1 active assignment created (no double assignment!)
    assert DroneAssignment.query.filter_by(status=AssignmentStatus.ACTIVE.value).count() == 1
    route_count_after_first = Route.query.count()

    # Re-run process_all -> MUST be idempotent (zero duplicate assignments or routes!)
    res2 = client.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).get_json()["report"]
    assert res2["summary"]["successful"] == 0
    assert DroneAssignment.query.filter_by(status=AssignmentStatus.ACTIVE.value).count() == 1
    assert Route.query.count() == route_count_after_first


def test_bulk_generate_routes_and_refresh_status_never_marks_delivered(client, mgmt_dataset):
    """generate_routes preserves valid routes; refresh_status never promotes simulated completion to DELIVERED."""
    _login(client, "dmop@example.org")
    r_tr = mgmt_dataset["r_tr"]
    d_ok = mgmt_dataset["d_ok"]
    rt_tr = Route.query.filter_by(delivery_request_id=r_tr.id).first()

    # Generate missing routes -> r_tr already has valid route so must be SKIPPED
    res = client.post("/analytics/api/deliveries/bulk/execute", json={"action": "generate_routes"}).get_json()["report"]
    tr_item = next(i for i in res["items"] if i["id"] == r_tr.id)
    assert tr_item["outcome"] == "SKIPPED"
    assert Route.query.filter_by(delivery_request_id=r_tr.id).count() == 1

    # Refresh status never marks any delivery DELIVERED
    before_delivered = DeliveryRequest.query.filter_by(status=RequestStatus.DELIVERED.value).count()
    res_ref = client.post("/analytics/api/deliveries/bulk/execute", json={"action": "refresh_status"}).get_json()["report"]
    assert res_ref["summary"]["failed"] == 0
    after_delivered = DeliveryRequest.query.filter_by(status=RequestStatus.DELIVERED.value).count()
    assert after_delivered == before_delivered


def test_rbac_and_requester_isolation_on_management_apis(client, mgmt_dataset, monkeypatch):
    """Requesters are scoped to own deliveries and blocked (403) from bulk processing; CSV selected export respects RBAC."""
    _login(client, "dmreq1@example.org")
    summary = client.get("/analytics/api/deliveries/management-summary").get_json()["summary"]
    assert summary["TOTAL"] == 5  # req1 owns 5, req2 owns 2

    # Bulk endpoints strictly forbidden
    assert client.post("/analytics/api/deliveries/bulk/preview", json={}).status_code == 403
    assert client.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).status_code == 403

    # Selected CSV export excludes req2's delivery even if requested by ID
    ids = f"{mgmt_dataset['r_crit'].id},{mgmt_dataset['r_done'].id}"
    csv_resp = client.get(f"/analytics/export/deliveries.csv?ids={ids}")
    assert csv_resp.status_code == 200
    csv_text = csv_resp.get_data(as_text=True)
    assert f"{mgmt_dataset['r_crit'].id}," in csv_text
    assert f"{mgmt_dataset['r_done'].id}," not in csv_text

    # Developer is also blocked from mutating bulk execute (ADMIN/OPERATOR only)
    client.post("/logout")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_EMAIL", "dmdev@local.invalid")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_PASSWORD", "DmDevPass!99")
    assert client.post(
        "/login/dev",
        data={"dev_role": "DEVELOPER", "dev_email": "dmdev@local.invalid", "dev_password": "DmDevPass!99"},
    ).status_code == 302
    assert client.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).status_code == 403
    assert "dm-btn-process-all" not in client.get("/analytics/deliveries").get_data(as_text=True)


def test_bulk_processing_csv_backend_persistence(monkeypatch, tmp_path, app):
    """Bulk process_all persists routes, waypoints, and drone assignments cleanly under STORAGE_BACKEND=csv."""
    csv_dir = tmp_path / "dm_csv"
    svc = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)
    for name in svc.table_names:
        svc.ensure_table_file(name)

    admin = User("CSV DM Admin", "csvdm@example.org", "CsvPass2026!", UserRole.ADMIN.value)
    svc.insert_record("users", {
        "id": 1, "full_name": admin.full_name, "email": admin.email,
        "password_hash": admin.password_hash, "role": admin.role, "is_active": True,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("drones", {
        "id": 1, "drone_code": "CSV-DM-01", "model_name": "AeroCSV Pro",
        "maximum_payload_kg": 5.0, "battery_capacity_wh": 900.0,
        "current_battery_wh": 880.0, "cruise_speed_kmh": 60.0,
        "status": DroneStatus.AVAILABLE.value, "is_decommissioned": False,
        "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
    })
    svc.insert_record("delivery_requests", {
        "id": 1, "request_reference": "REQ-CSV-DM-1", "requester_id": 1,
        "emergency_type": EmergencyType.BLOOD_SUPPLY.value,
        "pickup_latitude": 17.74227, "pickup_longitude": 83.33569,
        "destination_latitude": 17.72210, "destination_longitude": 83.28970,
        "payload_weight_kg": 1.2, "delivery_direction": "SEND",
        "priority": RequestPriority.HIGH.value, "status": RequestStatus.PENDING.value,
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
    assert c.post("/login", data={"email": "csvdm@example.org", "password": "CsvPass2026!"}).status_code == 302

    rep = c.post("/analytics/api/deliveries/bulk/execute", json={"action": "process_all"}).get_json()["report"]
    assert rep["summary"]["successful"] == 1, f"Unexpected report: {rep}"
    assert len(svc.read_records("routes")) == 1
    assert len(svc.read_records("route_waypoints")) >= 2
    assert len(svc.read_records("drone_assignments")) == 1
    assert svc.get_record("delivery_requests", 1)["status"] == RequestStatus.ASSIGNED.value
