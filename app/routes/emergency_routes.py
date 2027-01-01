"""Routes for Intelligent Drone Safety, Emergency Response, Diversion Map & Recovery Console."""

from __future__ import annotations

import os
from typing import Optional

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    render_template,
    request,
)

from app.extensions import db
from app.models.delivery_request import DeliveryRequest
from app.models.drone import Drone
from app.models.drone_assignment import DroneAssignment
from app.models.user import User, UserRole
from app.services.auth_service import AuthService, is_public_demo_mode, login_required
from app.services.delivery_management_service import _get_active_assignment, _get_valid_feasible_route
from app.services.emergency_safety_service import (
    DEV_TEST_SCENARIOS,
    EMERGENCY_TYPES,
    EmergencySafetyService,
)

emergency_bp = Blueprint("emergency", __name__)


def _is_production_runtime() -> bool:
    if os.getenv("VERCEL") == "1":
        return True
    if str(current_app.config.get("ENV", "")).lower() == "production":
        return True
    return os.getenv("FLASK_ENV", "").lower() == "production"


def _can_operate(user: Optional[User]) -> bool:
    return bool(user and user.role in (UserRole.ADMIN.value, UserRole.OPERATOR.value))


def _can_use_dev_console(user: Optional[User]) -> bool:
    if _is_production_runtime():
        return False
    if not user:
        return False
    return bool(
        is_public_demo_mode()
        or getattr(user, "is_public_demo", False)
        or user.role in (UserRole.ADMIN.value, UserRole.OPERATOR.value, "DEVELOPER")
    )


def _get_scoped_deliveries(user: User) -> list[DeliveryRequest]:
    """Return deliveries the active user is authorized to inspect."""
    if user.role in (UserRole.ADMIN.value, UserRole.OPERATOR.value, "DEVELOPER"):
        return DeliveryRequest.query.order_by(DeliveryRequest.id.desc()).limit(80).all()

    allowed = DeliveryRequest.query.filter_by(requester_id=user.id).order_by(DeliveryRequest.id.desc()).limit(50).all()
    if getattr(user, "is_public_demo", False):
        vizag = DeliveryRequest.query.filter_by(request_reference="DEMO-VIZAG-001").first()
        if vizag and all(r.id != vizag.id for r in allowed):
            allowed.insert(0, vizag)
    return allowed


def _is_request_accessible(user: User, req: DeliveryRequest) -> bool:
    if user.role in (UserRole.ADMIN.value, UserRole.OPERATOR.value, "DEVELOPER"):
        return True
    if req.requester_id == user.id:
        return True
    if getattr(user, "is_public_demo", False) and getattr(req, "request_reference", None) == "DEMO-VIZAG-001":
        return True
    return False


def _pick_default_request_id(deliveries: list[DeliveryRequest]) -> Optional[int]:
    if not deliveries:
        return None
    for d in deliveries:
        if getattr(d, "request_reference", None) == "DEMO-VIZAG-001":
            return d.id
    return deliveries[0].id


@emergency_bp.route("/emergencies", methods=["GET"])
@login_required
def dashboard():
    """Emergency Management Dashboard with KPIs, Diversion Map, Telemetry & Dev Testing Console."""
    user = AuthService.get_current_user()
    severity = request.args.get("severity", "ALL").strip().upper()
    category = request.args.get("category", "ALL").strip().upper()
    drone_filter = request.args.get("drone", "ALL").strip()
    delivery_filter = request.args.get("delivery_id", "").strip()

    data = EmergencySafetyService.get_emergency_dashboard_data(
        user=user,
        severity_filter=severity,
        category_filter=category,
        drone_filter=drone_filter,
        delivery_filter=delivery_filter,
    )

    scoped_deliveries = _get_scoped_deliveries(user)
    selected_delivery_id = None
    if delivery_filter.isdigit():
        cand = db.session.get(DeliveryRequest, int(delivery_filter))
        if cand and _is_request_accessible(user, cand):
            selected_delivery_id = cand.id
    if selected_delivery_id is None:
        selected_delivery_id = _pick_default_request_id(scoped_deliveries)

    initial_map_data = None
    initial_preflight = None
    if selected_delivery_id is not None:
        try:
            initial_map_data = EmergencySafetyService.get_emergency_map_data(selected_delivery_id)
            sel_req = db.session.get(DeliveryRequest, selected_delivery_id)
            asgn = _get_active_assignment(selected_delivery_id) or (
                DroneAssignment.query.filter_by(delivery_request_id=selected_delivery_id)
                .order_by(DroneAssignment.id.desc())
                .first()
            )
            sel_drone = db.session.get(Drone, asgn.drone_id) if (asgn and asgn.drone_id) else None
            sel_route = _get_valid_feasible_route(selected_delivery_id)
            initial_preflight = EmergencySafetyService.evaluate_preflight_safety(sel_req, sel_drone, route=sel_route)
        except LookupError:
            pass

    return render_template(
        "emergencies/dashboard.html",
        current_user=user,
        user=user,
        data=data,
        summary=data["summary"],
        incidents=data["incidents"],
        scoped_deliveries=scoped_deliveries,
        selected_delivery_id=selected_delivery_id,
        initial_map_data=initial_map_data,
        initial_preflight=initial_preflight,
        can_operate=_can_operate(user),
        can_dev_test=_can_use_dev_console(user),
        is_production=_is_production_runtime(),
        filters={
            "severity": severity,
            "category": category,
            "drone": drone_filter,
            "delivery_id": delivery_filter,
        },
        emergency_types=EMERGENCY_TYPES,
        dev_scenarios=DEV_TEST_SCENARIOS,
    )


@emergency_bp.route("/api/emergencies/summary", methods=["GET"])
@login_required
def api_summary():
    """Return scoped emergency summary KPIs and filtered incident list."""
    user = AuthService.get_current_user()
    data = EmergencySafetyService.get_emergency_dashboard_data(
        user=user,
        severity_filter=request.args.get("severity", "ALL"),
        category_filter=request.args.get("category", "ALL"),
        drone_filter=request.args.get("drone", "ALL"),
        delivery_filter=request.args.get("delivery_id", ""),
    )
    return jsonify({"status": "success", **data}), 200


@emergency_bp.route("/api/emergencies/preflight/<int:request_id>", methods=["GET"])
@login_required
def api_preflight(request_id: int):
    """Return Pre-Flight Safety Gate evaluation for a delivery request."""
    user = AuthService.get_current_user()
    req = db.session.get(DeliveryRequest, request_id)
    if not req:
        return jsonify({"status": "error", "error": "Delivery request not found."}), 404
    if not _is_request_accessible(user, req):
        return jsonify({"status": "error", "error": "Forbidden: You cannot view this delivery."}), 403

    asgn = _get_active_assignment(req.id) or (
        DroneAssignment.query.filter_by(delivery_request_id=req.id).order_by(DroneAssignment.id.desc()).first()
    )
    drone = db.session.get(Drone, asgn.drone_id) if (asgn and asgn.drone_id) else None
    route = _get_valid_feasible_route(req.id)
    report = EmergencySafetyService.evaluate_preflight_safety(req, drone, route=route)
    return jsonify({"status": "success", "delivery_request_id": req.id, "preflight": report}), 200


@emergency_bp.route("/api/emergencies/map-data/<int:request_id>", methods=["GET"])
@login_required
def api_map_data(request_id: int):
    """Return live emergency diversion map payload (verified landing sites, RTB, weather, health, battery)."""
    user = AuthService.get_current_user()
    req = db.session.get(DeliveryRequest, request_id)
    if not req:
        return jsonify({"status": "error", "error": "Delivery request not found."}), 404
    if not _is_request_accessible(user, req):
        return jsonify({"status": "error", "error": "Forbidden: You cannot view this delivery."}), 403

    map_data = EmergencySafetyService.get_emergency_map_data(req.id)
    asgn = _get_active_assignment(req.id) or (
        DroneAssignment.query.filter_by(delivery_request_id=req.id).order_by(DroneAssignment.id.desc()).first()
    )
    drone = db.session.get(Drone, asgn.drone_id) if (asgn and asgn.drone_id) else None
    route = _get_valid_feasible_route(req.id)
    preflight = EmergencySafetyService.evaluate_preflight_safety(req, drone, route=route)
    return jsonify({"status": "success", "map_data": map_data, "preflight": preflight}), 200


@emergency_bp.route("/api/emergencies/evaluate", methods=["POST"])
@login_required
def api_evaluate():
    """Evaluate and record an emergency event.

    Operators/Admins may evaluate operational or simulated incidents.
    Dev/Public-Demo users may ONLY record clearly tagged SIMULATED incidents.
    """
    user = AuthService.get_current_user()
    can_op = _can_operate(user)
    can_dev = _can_use_dev_console(user)
    if not can_op and not can_dev:
        return jsonify({"status": "error", "error": "Forbidden: Operator or Admin privileges required."}), 403

    payload = request.get_json(silent=True) or {}
    raw_req_id = payload.get("delivery_request_id")
    if not raw_req_id:
        return jsonify({"status": "error", "error": "delivery_request_id is required."}), 400
    try:
        req_id = int(raw_req_id)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "error": "delivery_request_id must be an integer."}), 400

    req = db.session.get(DeliveryRequest, req_id)
    if not req:
        return jsonify({"status": "error", "error": f"Delivery request #{req_id} not found."}), 404
    if not can_op and not _is_request_accessible(user, req):
        return jsonify({"status": "error", "error": "Forbidden: Delivery outside your scope."}), 403

    emergency_type = str(payload.get("emergency_type") or "").strip().upper()
    if emergency_type not in EMERGENCY_TYPES:
        return jsonify({"status": "error", "error": f"Unsupported emergency_type '{emergency_type}'."}), 400

    # Non-operators can NEVER record non-simulated hardware/operational faults
    requested_simulated = bool(payload.get("is_simulated", True))
    is_simulated = True if not can_op else requested_simulated
    if not can_op and not requested_simulated:
        return jsonify({"status": "error", "error": "Forbidden: Only Operators/Admins can trigger non-simulated faults."}), 403

    # Optional overrides & position
    curr_lat = payload.get("current_lat")
    curr_lon = payload.get("current_lon")
    battery_pct = payload.get("battery_pct")
    deduplicate = bool(payload.get("deduplicate", True))
    extra_overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None

    try:
        result = EmergencySafetyService.trigger_emergency_event(
            delivery_request_id=req.id,
            emergency_type=emergency_type,
            current_lat=float(curr_lat) if curr_lat is not None else None,
            current_lon=float(curr_lon) if curr_lon is not None else None,
            actor=user,
            battery_pct_override=float(battery_pct) if battery_pct is not None else None,
            extra_overrides=extra_overrides,
            is_simulated=is_simulated,
            deduplicate=deduplicate,
        )
    except (ValueError, LookupError) as exc:
        return jsonify({"status": "error", "error": str(exc)}), 400

    return jsonify({"status": "success", **result}), 200


@emergency_bp.route("/api/emergencies/<int:activity_id>/resolve", methods=["POST"])
@login_required
def api_resolve(activity_id: int):
    """Mark an emergency incident resolved (ADMIN / OPERATOR only)."""
    user = AuthService.get_current_user()
    if not _can_operate(user):
        return jsonify({"status": "error", "error": "Forbidden: Only Operators or Admins can resolve incidents."}), 403

    payload = request.get_json(silent=True) or {}
    note = str(payload.get("note") or "Reviewed and resolved by operator.").strip()[:200]
    try:
        incident = EmergencySafetyService.resolve_incident(activity_id, user, note=note)
    except LookupError as exc:
        return jsonify({"status": "error", "error": str(exc)}), 404

    return jsonify({"status": "success", "incident": incident}), 200


@emergency_bp.route("/api/emergencies/<int:request_id>/reassign-plan", methods=["POST"])
@login_required
def api_reassign_plan(request_id: int):
    """Evaluate safe replacement drones for recovery after an emergency."""
    user = AuthService.get_current_user()
    req = db.session.get(DeliveryRequest, request_id)
    if not req:
        return jsonify({"status": "error", "error": "Delivery request not found."}), 404
    if not _can_operate(user) and not _can_use_dev_console(user):
        return jsonify({"status": "error", "error": "Forbidden: Insufficient privileges."}), 403
    if not _can_operate(user) and not _is_request_accessible(user, req):
        return jsonify({"status": "error", "error": "Forbidden: Delivery outside your scope."}), 403

    try:
        plan = EmergencySafetyService.build_reassignment_plan(req.id)
    except LookupError as exc:
        return jsonify({"status": "error", "error": str(exc)}), 404
    return jsonify({"status": "success", "plan": plan}), 200


@emergency_bp.route("/api/emergencies/sim-scenario", methods=["POST"])
@login_required
def api_set_sim_scenario():
    """Activate a development-only SIMULATED emergency stress scenario (strictly 403 in production)."""
    if _is_production_runtime():
        return jsonify({"status": "error", "error": "Emergency simulation test scenarios are disabled in production."}), 403
    user = AuthService.get_current_user()
    if not _can_use_dev_console(user):
        return jsonify({"status": "error", "error": "Forbidden: Development testing console unavailable."}), 403

    payload = request.get_json(silent=True) or {}
    scenario_key = str(payload.get("scenario_key") or "").strip()
    delivery_id = payload.get("delivery_request_id")
    trigger_event = bool(payload.get("trigger_event", False))
    exclusive = bool(payload.get("exclusive", True))

    try:
        req_id = int(delivery_id) if delivery_id else None
    except (TypeError, ValueError):
        return jsonify({"status": "error", "error": "delivery_request_id must be an integer."}), 400

    try:
        scenario = EmergencySafetyService.set_sim_scenario(
            scenario_key,
            delivery_request_id=req_id,
            exclusive=exclusive,
        )
    except PermissionError as exc:
        return jsonify({"status": "error", "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"status": "error", "error": str(exc)}), 400

    incident_result = None
    map_data = None
    preflight = None
    if req_id:
        req = db.session.get(DeliveryRequest, req_id)
        if req and _is_request_accessible(user, req):
            if trigger_event:
                incident_result = EmergencySafetyService.trigger_emergency_event(
                    delivery_request_id=req_id,
                    emergency_type=scenario["emergency_type"],
                    actor=user,
                    extra_overrides=EmergencySafetyService._merged_overrides(),
                    is_simulated=True,
                    deduplicate=bool(payload.get("deduplicate", False)),
                    scenario_key=scenario_key,
                )
            map_data = EmergencySafetyService.get_emergency_map_data(req.id)
            asgn = _get_active_assignment(req.id) or (
                DroneAssignment.query.filter_by(delivery_request_id=req.id).order_by(DroneAssignment.id.desc()).first()
            )
            drone = db.session.get(Drone, asgn.drone_id) if (asgn and asgn.drone_id) else None
            route = _get_valid_feasible_route(req.id)
            preflight = EmergencySafetyService.evaluate_preflight_safety(req, drone, route=route)

    return jsonify({
        "status": "success",
        "scenario": scenario,
        "active_scenarios": list(EmergencySafetyService.get_active_scenarios().values()),
        "incident_result": incident_result,
        "map_data": map_data,
        "preflight": preflight,
    }), 200


@emergency_bp.route("/api/emergencies/sim-scenario/reset", methods=["POST"])
@login_required
def api_reset_sim_scenario():
    """Reset one or all development-only SIMULATED emergency stress scenarios (strictly 403 in production)."""
    if _is_production_runtime():
        return jsonify({"status": "error", "error": "Emergency simulation test scenarios are disabled in production."}), 403
    user = AuthService.get_current_user()
    if not _can_use_dev_console(user):
        return jsonify({"status": "error", "error": "Forbidden: Development testing console unavailable."}), 403

    payload = request.get_json(silent=True) or {}
    scenario_key = payload.get("scenario_key")
    EmergencySafetyService.reset_sim_scenario(str(scenario_key).strip() if scenario_key else None)
    return jsonify({
        "status": "success",
        "active_scenarios": list(EmergencySafetyService.get_active_scenarios().values()),
    }), 200
