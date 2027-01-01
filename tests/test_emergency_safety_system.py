"""Comprehensive tests for Intelligent Drone Safety, Emergency Response & Recovery Module."""

import pytest

from app import create_app
from app.extensions import db
from app.models.delivery_request import DeliveryRequest, EmergencyType, RequestPriority, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.notification import Notification
from app.models.request_activity import RequestActivity
from app.models.route import FeasibilityStatus, Route
from app.models.user import User, UserRole
from app.models.weather_intelligence import SafeDiversionLocation
from app.services.emergency_safety_service import EmergencySafetyService


@pytest.fixture(autouse=True)
def _reset_sim_state():
    EmergencySafetyService.reset_sim_scenario()
    yield
    EmergencySafetyService.reset_sim_scenario()


def _seed_users():
    op = User(full_name="Ops User", email="ops_em@test.local", password="Password123!", role=UserRole.OPERATOR.value)
    req_a = User(full_name="Req A", email="reqa_em@test.local", password="Password123!", role=UserRole.REQUESTER.value)
    req_b = User(full_name="Req B", email="reqb_em@test.local", password="Password123!", role=UserRole.REQUESTER.value)
    db.session.add_all([op, req_a, req_b])
    db.session.commit()
    return op, req_a, req_b


def _seed_drone(code="DRN-SAFE-1", battery_wh=900.0, cap_wh=1000.0, payload_kg=6.0, status=DroneStatus.AVAILABLE.value):
    d = Drone(
        drone_code=code,
        model_name="AeroMed X4",
        maximum_payload_kg=payload_kg,
        cruise_speed_kmh=60.0,
        battery_capacity_wh=cap_wh,
        current_battery_wh=battery_wh,
        status=status,
    )
    db.session.add(d)
    db.session.commit()
    return d


def _seed_request(requester_id, pickup=(12.9716, 77.5946), dest=(12.9900, 77.6100), payload_kg=2.0, ref="EM-TEST-001"):
    r = DeliveryRequest(
        requester_id=requester_id,
        pickup_latitude=pickup[0],
        pickup_longitude=pickup[1],
        destination_latitude=dest[0],
        destination_longitude=dest[1],
        payload_weight_kg=payload_kg,
        emergency_type=EmergencyType.BLOOD_SUPPLY.value,
        priority=RequestPriority.CRITICAL.value,
        status=RequestStatus.IN_TRANSIT.value,
        request_reference=ref,
    )
    db.session.add(r)
    db.session.commit()
    return r


def _seed_route_and_assignment(req_id, drone_id, dist_km=2.8):
    route = Route(
        delivery_request_id=req_id,
        algorithm_name="DIJKSTRA",
        estimated_distance_km=dist_km,
        estimated_duration_minutes=4.0,
        estimated_energy_wh=42.0,
        feasibility_status=FeasibilityStatus.FEASIBLE.value,
    )
    db.session.add(route)
    db.session.commit()
    asgn = DroneAssignment(
        delivery_request_id=req_id,
        drone_id=drone_id,
        route_id=route.id,
        status=AssignmentStatus.ACTIVE.value,
    )
    db.session.add(asgn)
    db.session.commit()
    return route, asgn


def _login_as(client, user):
    with client.session_transaction() as sess:
        sess["user_id"] = user.id
        sess["user_role"] = user.role
        sess["user_name"] = user.full_name
        sess["user_email"] = user.email


def test_battery_reserve_insufficient_energy_never_claims_safe_return():
    res = EmergencySafetyService.predict_battery_mission(
        current_battery_wh=120.0,
        battery_capacity_wh=1000.0,
        cargo_weight_kg=4.0,
        route_distance_km=18.0,
        cruise_speed_kmh=60.0,
        wind_speed_mps=8.0,
        actual_simulated_consumed_wh=95.0,
    )
    assert res["status"] in ("INSUFFICIENT ENERGY", "CRITICAL BATTERY")
    assert res["can_safely_return"] is False
    assert res["source"] == "SIMULATED"
    assert res["actual_simulated_consumed_wh"] == 95.0
    assert "variance_wh" in res


def test_weather_risk_four_tier_classification():
    assert EmergencySafetyService.classify_weather_risk(3.0, 4.0, 0.0, 10.0) == "SAFE"
    assert EmergencySafetyService.classify_weather_risk(8.0, 8.5, 0.5, 8.0) == "CAUTION"
    assert EmergencySafetyService.classify_weather_risk(10.0, 10.5, 1.0, 6.0) == "HIGH RISK"
    assert EmergencySafetyService.classify_weather_risk(14.5, 18.0, 0.0, 6.0) == "UNSAFE"
    assert EmergencySafetyService.classify_weather_risk(3.0, 4.0, 11.0, 6.0) == "UNSAFE"
    assert EmergencySafetyService.classify_weather_risk(3.0, 4.0, 0.0, 2.0) == "UNSAFE"


def test_preflight_blocks_payload_overload_and_unsafe_weather():
    _, req_a, _ = _seed_users()
    drone = _seed_drone(payload_kg=3.0, battery_wh=950.0, cap_wh=1000.0)
    req = _seed_request(req_a.id, payload_kg=5.5)

    pf = EmergencySafetyService.evaluate_preflight_safety(
        req, drone, extra_overrides={"wind_speed_mps": 16.0, "precipitation_mmh": 10.0}
    )
    assert pf["approved"] is False
    joined = " | ".join(pf["blocking_reasons"])
    assert "Payload overload" in joined
    assert "Weather UNSAFE" in joined


def test_motor_failure_and_gps_loss_decisions():
    op, req_a, _ = _seed_users()
    drone = _seed_drone()
    req = _seed_request(req_a.id)
    _seed_route_and_assignment(req.id, drone.id)

    motor = EmergencySafetyService.trigger_emergency_event(
        req.id, "MOTOR_FAILURE", actor=op, extra_overrides={"motor_health_pct": 15.0}, is_simulated=True, deduplicate=False
    )
    assert motor["incident"]["decision"] == "CRITICAL_OPERATOR_INTERVENTION"
    assert motor["incident"]["severity"] == "CRITICAL"

    gps = EmergencySafetyService.trigger_emergency_event(
        req.id, "GPS_SIGNAL_LOST", actor=op, extra_overrides={"navigation_signal_pct": 10.0}, is_simulated=True, deduplicate=False
    )
    assert gps["incident"]["decision"] == "RETURN_TO_BASE"
    assert gps["incident"]["is_simulated"] is True


def test_emergency_diversion_uses_real_verified_sites():
    op, req_a, _ = _seed_users()
    site = SafeDiversionLocation(
        name="Verified Central Helipad",
        code="DIV-TEST-01",
        latitude=12.9750,
        longitude=77.5960,
        elevation_m=920.0,
        max_drone_capacity=4,
        is_active=True,
        has_charging_station=True,
    )
    db.session.add(site)
    drone = _seed_drone(battery_wh=850.0, cap_wh=1000.0)
    req = _seed_request(req_a.id, pickup=(12.9716, 77.5946), dest=(13.0200, 77.6400))
    _seed_route_and_assignment(req.id, drone.id)

    res = EmergencySafetyService.trigger_emergency_event(
        req.id, "ROUTE_BLOCKED", current_lat=12.9740, current_lon=77.5955,
        actor=op, extra_overrides={"wind_speed_mps": 10.5}, is_simulated=True,
    )
    assert res["incident"]["decision"] == "EMERGENCY_DIVERSION"
    assert res["incident"]["selected_site"]["code"] == "DIV-TEST-01"


def test_no_safe_landing_option_escalates_honestly():
    # Far away (Visakhapatnam) with no local verified sites and critical comms loss
    opts = EmergencySafetyService.evaluate_emergency_options(
        current_lat=17.7100, current_lon=83.3100,
        base_lat=17.7423, base_lon=83.3357,
        battery_wh=60.0, battery_cap_wh=1000.0,
        cargo_weight_kg=3.0, cruise_speed_kmh=60.0,
        weather={"risk_level": "UNSAFE", "wind_speed_mps": 16.0},
        health={"status": "FAULT", "faults": ["COMMUNICATION_LOST"]},
        emergency_type="COMMUNICATION_LOST",
    )
    assert opts["decision"] == "CRITICAL_OPERATOR_INTERVENTION"
    assert opts["selected_site"] is None
    assert opts["rtb_option"]["feasible"] is False


def test_duplicate_emergency_events_are_deduplicated():
    op, req_a, _ = _seed_users()
    drone = _seed_drone()
    req = _seed_request(req_a.id)
    _seed_route_and_assignment(req.id, drone.id)

    first = EmergencySafetyService.trigger_emergency_event(req.id, "ROUTE_BLOCKED", actor=op, is_simulated=True, deduplicate=True)
    second = EmergencySafetyService.trigger_emergency_event(req.id, "ROUTE_BLOCKED", actor=op, is_simulated=True, deduplicate=True)
    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert first["incident"]["id"] == second["incident"]["id"]


def test_notification_isolation_between_requesters():
    op, req_a, req_b = _seed_users()
    drone = _seed_drone()
    req = _seed_request(req_a.id)
    _seed_route_and_assignment(req.id, drone.id)

    EmergencySafetyService.trigger_emergency_event(req.id, "BATTERY_CRITICAL", actor=op, battery_pct_override=12.0, is_simulated=True)

    a_notifs = Notification.query.filter_by(user_id=req_a.id).all()
    b_notifs = Notification.query.filter_by(user_id=req_b.id).all()
    op_notifs = Notification.query.filter_by(target_role=UserRole.OPERATOR.value).all()
    assert len(a_notifs) >= 1
    assert len(b_notifs) == 0
    assert len(op_notifs) >= 1


def test_non_simulated_fault_marks_drone_maintenance_and_preserves_status():
    op, req_a, _ = _seed_users()
    bad_drone = _seed_drone(code="DRN-BAD", battery_wh=900.0, payload_kg=5.0)
    backup_drone = _seed_drone(code="DRN-OK", battery_wh=950.0, payload_kg=8.0)
    req = _seed_request(req_a.id, payload_kg=2.0)
    _seed_route_and_assignment(req.id, bad_drone.id, dist_km=2.8)

    EmergencySafetyService.trigger_emergency_event(req.id, "MOTOR_FAILURE", actor=op, is_simulated=False)
    db.session.refresh(bad_drone)
    db.session.refresh(req)
    assert bad_drone.status == DroneStatus.MAINTENANCE.value
    assert req.status != RequestStatus.DELIVERED.value

    plan = EmergencySafetyService.build_reassignment_plan(req.id)
    assert plan["can_reassign"] is True
    assert plan["recommended_drone_code"] == backup_drone.drone_code


def test_rbac_and_dashboard_routes(client):
    op, req_a, req_b = _seed_users()
    drone = _seed_drone()
    req = _seed_request(req_a.id)
    _seed_route_and_assignment(req.id, drone.id)

    inc = EmergencySafetyService.trigger_emergency_event(req.id, "EXCESSIVE_VIBRATION", actor=op, is_simulated=True)
    act_id = inc["incident"]["id"]

    # Requester B cannot access Requester A's preflight or resolve incidents
    _login_as(client, req_b)
    assert client.get(f"/api/emergencies/preflight/{req.id}").status_code == 403
    assert client.post(f"/api/emergencies/{act_id}/resolve", json={}).status_code == 403
    assert client.get("/emergencies").status_code == 200

    # Operator can view dashboard, run simulated scenario, reset, and resolve incident
    _login_as(client, op)
    resp = client.get("/emergencies")
    assert resp.status_code == 200
    assert b"Emergency Management" in resp.data
    assert b"SIMULATED" in resp.data

    sim = client.post("/api/emergencies/sim-scenario", json={
        "scenario_key": "strong_wind", "delivery_request_id": req.id, "trigger_event": True,
    })
    assert sim.status_code == 200
    assert sim.get_json()["status"] == "success"

    rst = client.post("/api/emergencies/sim-scenario/reset", json={"scenario_key": "strong_wind"})
    assert rst.status_code == 200
    assert rst.get_json()["active_scenarios"] == []

    res = client.post(f"/api/emergencies/{act_id}/resolve", json={"note": "Checked OK"})
    assert res.status_code == 200
    assert res.get_json()["incident"]["resolved"] is True
    assert RequestActivity.query.filter_by(action="EMERGENCY_RESOLVED").count() == 1


def test_production_blocks_sim_scenarios(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(PermissionError):
        EmergencySafetyService.set_sim_scenario("strong_wind")


def test_csv_storage_compatibility(tmp_path, monkeypatch):
    from app.services.csv_storage_service import CsvStorageService

    csv_dir = tmp_path / "csv_em"
    svc = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)
    for name in svc.table_names:
        svc.ensure_table_file(name)

    monkeypatch.setenv("STORAGE_BACKEND", "csv")
    monkeypatch.setenv("CSV_STORAGE_DIR", str(csv_dir))
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "0")
    csv_app = create_app("development")
    csv_app.config["TESTING"] = True
    csv_app.config["WTF_CSRF_ENABLED"] = False
    with csv_app.app_context():
        op = User(full_name="CSV Op", email="csvop@test.local", password="Password123!", role=UserRole.OPERATOR.value)
        db.session.add(op)
        db.session.commit()
        d = Drone(
            drone_code="CSV-DRN-1", model_name="Test", maximum_payload_kg=5.0, cruise_speed_kmh=50.0,
            battery_capacity_wh=1000.0, current_battery_wh=800.0, status=DroneStatus.AVAILABLE.value,
        )
        db.session.add(d)
        r = DeliveryRequest(
            requester_id=op.id, pickup_latitude=12.97, pickup_longitude=77.59,
            destination_latitude=12.99, destination_longitude=77.61, payload_weight_kg=1.5,
            emergency_type=EmergencyType.DISASTER_RELIEF.value,
            priority=RequestPriority.MEDIUM.value, status=RequestStatus.IN_TRANSIT.value,
        )
        db.session.add(r)
        db.session.commit()
        out = EmergencySafetyService.trigger_emergency_event(r.id, "BATTERY_CRITICAL", actor=op, battery_pct_override=14.0, is_simulated=True)
        assert out["incident"]["emergency_type"] == "BATTERY_CRITICAL"
        summary = EmergencySafetyService.get_emergency_dashboard_data(op)["summary"]
        assert summary["active_emergencies"] >= 1
        db.session.remove()


def test_all_nine_scenarios_independent_execution_and_reset(client):
    """Every one of the 9 scenarios runs independently with zero cross-contamination and resets cleanly."""
    op, req_a, _ = _seed_users()
    drone = _seed_drone(code="DRN-9SC", battery_wh=1000.0, cap_wh=1000.0, payload_kg=8.5)
    req = _seed_request(req_a.id, pickup=(17.7423, 83.3357), dest=(17.7100, 83.2900), payload_kg=2.0, ref="EM-9SC")
    _seed_route_and_assignment(req.id, drone.id, dist_km=6.2)
    _login_as(client, op)

    expected = {
        "sudden_battery_drop": ("Sudden Battery Drop", "BATTERY_CRITICAL", "Battery"),
        "strong_wind": ("Strong Wind (16.5 m/s)", "WEATHER_UNSAFE", "Wind"),
        "heavy_rainfall": ("Heavy Rainfall (14 mm/h)", "WEATHER_UNSAFE", "rain"),
        "excessive_payload": ("Excessive Payload", "PAYLOAD_OVERLOAD", "Payload overload"),
        "motor_failure": ("Motor Failure (Rotor #2)", "MOTOR_FAILURE", "MOTOR_FAILURE"),
        "gps_loss": ("GPS Signal Loss", "GPS_SIGNAL_LOST", "GPS_SIGNAL_LOST"),
        "communication_failure": ("Communication Failure", "COMMUNICATION_LOST", "COMMUNICATION_LOST"),
        "route_blockage": ("Route Blockage", "ROUTE_BLOCKED", "Route blocked"),
        "excessive_vibration": ("Excessive Vibration", "EXCESSIVE_VIBRATION", "EXCESSIVE_VIBRATION"),
    }

    seen_ids = set()
    for key, (label, etype, block_needle) in expected.items():
        resp = client.post("/api/emergencies/sim-scenario", json={
            "scenario_key": key,
            "delivery_request_id": req.id,
            "trigger_event": True,
            "exclusive": True,
            "deduplicate": False,
        })
        assert resp.status_code == 200, f"{key} failed: {resp.data}"
        data = resp.get_json()
        assert data["status"] == "success"

        # Exactly 1 active scenario (no contamination from previous scenario!)
        active = data["active_scenarios"]
        assert len(active) == 1, f"{key} contaminated by: {active}"
        assert active[0]["key"] == key
        assert active[0]["label"] == label

        # Fresh incident record created (not silently reused)
        inc_res = data["incident_result"]
        assert inc_res["deduplicated"] is False
        assert inc_res["incident"]["id"] not in seen_ids
        seen_ids.add(inc_res["incident"]["id"])
        assert inc_res["incident"]["emergency_type"] == etype
        assert inc_res["incident"]["scenario_key"] == key
        assert inc_res["incident"]["scenario_label"] == label

        # Map data & pre-flight gate reflect THIS scenario only
        md = data["map_data"]
        pf = data["preflight"]
        assert md["active_scenario_key"] == key
        assert md["scenario_evaluation"]["title"] == label
        assert len(md["scenario_evaluation"]["findings"]) >= 4
        assert pf["approved"] is False
        joined_blocks = " | ".join(pf["blocking_reasons"]).lower()
        assert block_needle.lower() in joined_blocks, f"{key} missing '{block_needle}' in {joined_blocks}"

        if key == "route_blockage":
            assert md["route_blocked"] is True
            assert md["options"]["detour_route"] is not None
            assert len(md["options"]["detour_route"]) >= 3
            assert md["options"]["detour_source"] == "SIMULATED_DETOUR_PREVIEW"
        else:
            assert md["route_blocked"] is False

        if key == "excessive_payload":
            assert pf["payload"]["overloaded"] is True
            assert pf["payload"]["effective_kg"] > pf["payload"]["max_capacity_kg"]
            assert md["options"]["decision"] == "DISPATCH_BLOCKED"
        else:
            assert pf["payload"]["overloaded"] is False

        if key == "heavy_rainfall":
            assert md["weather"]["precipitation_mmh"] == 14.0
            assert md["weather"]["visibility_km"] == 2.1
            assert md["weather"]["wind_speed_mps"] < 12.0  # Not contaminated by strong_wind!

        if key == "strong_wind":
            assert md["weather"]["wind_speed_mps"] == 16.5
            assert md["weather"]["precipitation_mmh"] == 0.0  # Not contaminated by heavy_rainfall!

        # Reset restores baseline
        rst = client.post("/api/emergencies/sim-scenario/reset", json={"scenario_key": key})
        assert rst.status_code == 200
        assert rst.get_json()["active_scenarios"] == []

        base_md = client.get(f"/api/emergencies/map-data/{req.id}").get_json()
        assert base_md["preflight"]["approved"] is True
        assert base_md["map_data"]["active_scenario_key"] is None
        assert base_md["map_data"]["scenario_evaluation"] is None


def test_combined_faults_and_selective_reset_isolated_from_single_runs(client):
    """Multi-fault combination testing (exclusive=False) works and resets cleanly without contaminating later runs."""
    op, req_a, _ = _seed_users()
    drone = _seed_drone(code="DRN-CMB", battery_wh=1000.0, cap_wh=1000.0, payload_kg=8.0)
    req = _seed_request(req_a.id, pickup=(12.9716, 77.5946), dest=(12.9900, 77.6100), payload_kg=2.0, ref="EM-CMB")
    _seed_route_and_assignment(req.id, drone.id, dist_km=2.8)
    _login_as(client, op)

    client.post("/api/emergencies/sim-scenario", json={
        "scenario_key": "sudden_battery_drop", "delivery_request_id": req.id, "exclusive": True,
    })
    comb = client.post("/api/emergencies/sim-scenario", json={
        "scenario_key": "strong_wind", "delivery_request_id": req.id, "exclusive": False,
    }).get_json()

    keys = {s["key"] for s in comb["active_scenarios"]}
    assert keys == {"sudden_battery_drop", "strong_wind"}
    assert comb["preflight"]["approved"] is False
    blocks = " | ".join(comb["preflight"]["blocking_reasons"])
    assert "Battery safety failure" in blocks
    assert "Weather UNSAFE" in blocks

    # Selective reset clears ONLY strong_wind
    sel_rst = client.post("/api/emergencies/sim-scenario/reset", json={"scenario_key": "strong_wind"}).get_json()
    assert [s["key"] for s in sel_rst["active_scenarios"]] == ["sudden_battery_drop"]

    # Subsequent exclusive scenario clears sudden_battery_drop cleanly
    solo = client.post("/api/emergencies/sim-scenario", json={
        "scenario_key": "gps_loss", "delivery_request_id": req.id, "exclusive": True,
    }).get_json()
    assert [s["key"] for s in solo["active_scenarios"]] == ["gps_loss"]
    assert solo["preflight"]["battery"]["initial_battery_pct"] == 100.0
    assert solo["preflight"]["weather"]["risk_level"] != "UNSAFE"
    assert "GPS_SIGNAL_LOST" in solo["preflight"]["health"]["faults"]

