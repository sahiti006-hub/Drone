"""Failed Delivery Recovery, Failure Diagnosis & Safe Retry Service.

Design guarantees:
- Reuses existing RequestActivity table (zero new DB tables, zero migrations).
- 100% compatible with both SQLite and STORAGE_BACKEND=csv.
- Never marks a delivery as DELIVERED during recovery, assignment, routing, or retry.
- Enforces configurable max retry attempts (default: 3) to prevent infinite loops.
- Preserves original failure records and appends every retry/diagnosis immutably.
- Per-delivery commit/rollback isolation with zero duplicate assignments.
- Strict separation of: operational status vs. simulation status vs. recovery status.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from app.extensions import db
from app.models.delivery_request import DeliveryRequest, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.request_activity import RequestActivity
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.user import User, UserRole
from app.models.weather_snapshot import WeatherSnapshot
from app.services.assignment_service import (
    AssignmentService,
    AssignmentServiceError,
    ConflictingAssignmentError,
    InfeasibleAssignmentError,
)
from app.services.delivery_management_service import (
    _find_available_drones,
    _get_active_assignment,
    _get_valid_feasible_route,
    _persist_route_from_candidate,
    _pick_best_drone_for_request,
    _validate_coordinates,
    classify_operational_status,
)
from app.services.route_optimizer import RouteOptimizer, haversine_distance
from app.services.weather_service import WeatherService

# Configurable retry cap (defaults to 3)
def get_max_retry_attempts() -> int:
    try:
        return max(1, int(os.getenv("RECOVERY_MAX_RETRIES", "3")))
    except ValueError:
        return 3


FAILURE_CATEGORIES: Dict[str, Dict[str, Any]] = {
    "NO_AVAILABLE_DRONE": {
        "label": "No available drone",
        "recommended_action": "Search for a suitable available drone or move to Waiting for Drone.",
        "auto_recoverable": True,
    },
    "INSUFFICIENT_BATTERY": {
        "label": "Drone battery insufficient",
        "recommended_action": "Reassign a drone with sufficient battery capacity and safety reserve.",
        "auto_recoverable": True,
    },
    "INSUFFICIENT_CAPACITY": {
        "label": "Drone capacity insufficient",
        "recommended_action": "Find a higher-payload drone or review cargo weight.",
        "auto_recoverable": True,
    },
    "INVALID_OR_MISSING_ROUTE": {
        "label": "Invalid or missing route",
        "recommended_action": "Regenerate a feasible route using the route optimizer.",
        "auto_recoverable": True,
    },
    "ROUTE_OPTIMIZATION_FAILURE": {
        "label": "Route optimization failure",
        "recommended_action": "Retry route optimization or inspect coordinates/constraints manually.",
        "auto_recoverable": True,
    },
    "WEATHER_RESTRICTION": {
        "label": "Weather restriction",
        "recommended_action": "Recheck weather safety thresholds; hold until conditions clear.",
        "auto_recoverable": False,
    },
    "DRONE_UNAVAILABLE_OR_MAINTENANCE": {
        "label": "Drone unavailable or maintenance",
        "recommended_action": "Reassign an available active drone outside maintenance/charging.",
        "auto_recoverable": True,
    },
    "ASSIGNMENT_CONFLICT": {
        "label": "Assignment conflict",
        "recommended_action": "Resolve conflicting active drone/request assignments before retrying.",
        "auto_recoverable": False,
    },
    "DELIVERY_VALIDATION_FAILURE": {
        "label": "Delivery validation failure",
        "recommended_action": "Manual intervention required to fix invalid coordinates or cargo weight.",
        "auto_recoverable": False,
    },
    "PROCESSING_ERROR": {
        "label": "Previous processing error",
        "recommended_action": "Revalidate delivery state and retry processing safely.",
        "auto_recoverable": True,
    },
    "UNKNOWN_FAILURE": {
        "label": "Unknown failure",
        "recommended_action": "Inspect delivery history and diagnose manually.",
        "auto_recoverable": True,
    },
}

VALID_RECOVERY_ACTIONS = frozenset({
    "recover_all",
    "recover_selected",
    "retry_routes",
    "reassign_drones",
    "refresh_diagnosis",
})

RECOVERY_ACTION_PREFIX = "RECOVERY_"
RETRY_BACKOFF_MINUTES = 5


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def _append_recovery_event(
    req: DeliveryRequest,
    action: str,
    to_status: str,
    reason: str,
    user: Optional[User] = None,
    metadata: Optional[Dict[str, Any]] = None,
    from_status: Optional[str] = None,
) -> RequestActivity:
    """Append an immutable recovery audit event into request_activities."""
    event = RequestActivity(
        delivery_request_id=req.id,
        from_status=from_status or req.status,
        to_status=to_status,
        action=action,
        actor_id=user.id if (user and getattr(user, "id", 0)) else None,
        actor_role=user.role if user else "SYSTEM",
        reason=(reason or "")[:250],
        metadata=metadata or {},
    )
    db.session.add(event)
    return event


def _get_recovery_activities(request_id: int) -> List[RequestActivity]:
    return (
        RequestActivity.query
        .filter_by(delivery_request_id=request_id)
        .order_by(RequestActivity.created_at.asc(), RequestActivity.id.asc())
        .all()
    )


def _is_failed_delivery(req: DeliveryRequest) -> tuple[bool, Optional[DroneAssignment]]:
    """Determine if a delivery is currently in a failed operational state."""
    latest_asgn = (
        DroneAssignment.query
        .filter_by(delivery_request_id=req.id)
        .order_by(DroneAssignment.id.desc())
        .first()
    )
    op = classify_operational_status(
        db_status=req.status,
        assignment_status=latest_asgn.status if latest_asgn else None,
        has_active_assignment=bool(latest_asgn and latest_asgn.status == AssignmentStatus.ACTIVE.value),
        has_valid_route=bool(_get_valid_feasible_route(req.id)),
    )
    return (op == "FAILED"), latest_asgn


def _ensure_original_failure_logged(req: DeliveryRequest, diagnosis: Dict[str, Any]) -> None:
    """Ensure the original failure event exists immutably without ever overwriting it."""
    existing = [
        a for a in _get_recovery_activities(req.id)
        if a.action == "RECOVERY_FAILURE_RECORDED"
    ]
    if existing:
        return
    _append_recovery_event(
        req=req,
        action="RECOVERY_FAILURE_RECORDED",
        to_status=req.status,
        reason=f"{diagnosis['failure_label']}: {diagnosis['failure_detail']}",
        user=None,
        metadata={
            "failure_category": diagnosis["failure_category"],
            "source": "diagnosis_baseline",
        },
    )


class DeliveryRecoveryService:
    """Diagnoses failed deliveries, tracks retry limits/history, and executes safe recovery."""

    @classmethod
    def diagnose_delivery(cls, req: DeliveryRequest) -> Dict[str, Any]:
        """Inspect real DB state to determine actual failure category, eligibility, and retry state."""
        max_retries = get_max_retry_attempts()
        activities = _get_recovery_activities(req.id)

        retry_events = [a for a in activities if a.action == "RECOVERY_RETRY_STARTED"]
        failure_events = [a for a in activities if a.action == "RECOVERY_FAILURE_RECORDED"]
        recovered_events = [a for a in activities if a.action == "RECOVERY_RECOVERED"]
        last_retry = retry_events[-1] if retry_events else None
        original_failure = failure_events[0] if failure_events else None

        retry_count = len(retry_events)
        last_retry_at = last_retry.created_at if last_retry else None
        next_eligible_retry_at = (
            (last_retry_at + timedelta(minutes=RETRY_BACKOFF_MINUTES))
            if (last_retry_at and retry_count < max_retries)
            else None
        )

        latest_asgn = (
            DroneAssignment.query
            .filter_by(delivery_request_id=req.id)
            .order_by(DroneAssignment.id.desc())
            .first()
        )
        active_asgn = _get_active_assignment(req.id)
        valid_route = _get_valid_feasible_route(req.id)
        any_route = (
            Route.query
            .filter_by(delivery_request_id=req.id)
            .order_by(Route.id.desc())
            .first()
        )
        assigned_drone = (
            db.session.get(Drone, latest_asgn.drone_id)
            if (latest_asgn and latest_asgn.drone_id)
            else None
        )
        available_drones = _find_available_drones()

        # Diagnose root cause from concrete evidence
        coords_ok, coord_err = _validate_coordinates(req)
        payload_kg = float(req.payload_weight_kg or 0)
        weather_snap = (
            WeatherSnapshot.query
            .filter_by(delivery_request_id=req.id)
            .order_by(WeatherSnapshot.captured_at.desc())
            .first()
        )
        weather_unsafe = False
        weather_msg = None
        if weather_snap:
            ws = float(weather_snap.wind_speed)
            vis = float(weather_snap.visibility)
            pr = float(weather_snap.precipitation)
            if (
                ws > WeatherService.DEFAULT_MAX_WIND_SPEED_MPS
                or vis < WeatherService.DEFAULT_MIN_VISIBILITY_KM
                or pr > WeatherService.DEFAULT_MAX_PRECIPITATION_MMH
            ):
                weather_unsafe = True
                weather_msg = f"Unsafe weather snapshot ({weather_snap.weather_summary}: wind {ws} m/s, vis {vis} km, rain {pr} mm/h)."

        failure_category = "UNKNOWN_FAILURE"
        failure_detail = req.rejection_reason or "Delivery entered failed state without a detailed error code."

        if not coords_ok:
            failure_category = "DELIVERY_VALIDATION_FAILURE"
            failure_detail = coord_err or "Invalid pickup or destination coordinates."
        elif payload_kg <= 0:
            failure_category = "DELIVERY_VALIDATION_FAILURE"
            failure_detail = "Payload weight must be greater than 0 kg."
        elif weather_unsafe:
            failure_category = "WEATHER_RESTRICTION"
            failure_detail = weather_msg or "Severe weather restriction active."
        elif active_asgn and latest_asgn and active_asgn.id != latest_asgn.id:
            failure_category = "ASSIGNMENT_CONFLICT"
            failure_detail = f"Conflicting active assignment #{active_asgn.id} detected."
        elif assigned_drone and (
            assigned_drone.is_decommissioned
            or assigned_drone.status in (DroneStatus.MAINTENANCE.value, DroneStatus.CHARGING.value)
        ):
            failure_category = "DRONE_UNAVAILABLE_OR_MAINTENANCE"
            failure_detail = f"Assigned drone {assigned_drone.drone_code} is unavailable ({assigned_drone.status})."
        elif not valid_route:
            if any_route and any_route.feasibility_status == FeasibilityStatus.INFEASIBLE.value:
                failure_category = "ROUTE_OPTIMIZATION_FAILURE"
                failure_detail = any_route.rejection_reason or "Existing route marked infeasible."
            else:
                failure_category = "INVALID_OR_MISSING_ROUTE"
                failure_detail = "No valid saved route with at least 2 waypoints exists."
        elif not available_drones:
            failure_category = "NO_AVAILABLE_DRONE"
            failure_detail = "No available drones are currently free for reassignment."
        else:
            # Check capacity & battery against available drones
            best_drone, match_err = _pick_best_drone_for_request(req, valid_route, available_drones)
            if not best_drone:
                msg_low = (match_err or "").lower()
                if "capacity" in msg_low:
                    failure_category = "INSUFFICIENT_CAPACITY"
                elif "battery" in msg_low:
                    failure_category = "INSUFFICIENT_BATTERY"
                else:
                    failure_category = "NO_AVAILABLE_DRONE"
                failure_detail = match_err or "No suitable drone meets capacity and battery requirements."
            elif any(a.action == "RECOVERY_RETRY_FAILED" for a in activities):
                failure_category = "PROCESSING_ERROR"
                last_fail = [a for a in activities if a.action == "RECOVERY_RETRY_FAILED"][-1]
                failure_detail = last_fail.reason or "Previous recovery attempt encountered a processing error."
            elif latest_asgn and latest_asgn.status == AssignmentStatus.FAILED.value:
                failure_category = "PROCESSING_ERROR"
                failure_detail = f"Previous mission assignment (#{latest_asgn.id}) ended in FAILED status."

        cat_meta = FAILURE_CATEGORIES[failure_category]
        manual_required = (
            retry_count >= max_retries
            or failure_category in ("DELIVERY_VALIDATION_FAILURE", "ASSIGNMENT_CONFLICT")
        )
        eligible = (not manual_required) and (failure_category != "WEATHER_RESTRICTION")

        # Determine recovery lifecycle state
        is_failed_now, _ = _is_failed_delivery(req)
        if not is_failed_now:
            recovery_status = "RECOVERED" if recovered_events else "NONE"
        elif manual_required:
            recovery_status = "MANUAL_INTERVENTION"
        elif failure_category == "WEATHER_RESTRICTION":
            recovery_status = "WAITING_FOR_DRONE"
        elif activities and activities[-1].action == "RECOVERY_RETRY_STARTED":
            recovery_status = "RETRYING"
        elif eligible:
            recovery_status = "RECOVERY_READY"
        else:
            recovery_status = "FAILED"

        failure_ts = (
            original_failure.created_at
            if original_failure
            else (latest_asgn.completed_at if (latest_asgn and latest_asgn.completed_at) else req.updated_at or req.created_at)
        )

        # Route distance (accurate Haversine if route exists)
        dist_km = None
        if valid_route:
            wps = RouteWaypoint.query.filter_by(route_id=valid_route.id).order_by(RouteWaypoint.sequence_number).all()
            if len(wps) >= 2:
                dist_km = round(
                    sum(
                        haversine_distance(
                            float(wps[i].latitude), float(wps[i].longitude),
                            float(wps[i + 1].latitude), float(wps[i + 1].longitude),
                        )
                        for i in range(len(wps) - 1)
                    ),
                    3,
                )

        return {
            "id": req.id,
            "reference": req.request_reference or f"REQ-{req.id}",
            "priority": req.priority,
            "db_status": req.status,
            "pickup": f"{float(req.pickup_latitude):.4f}, {float(req.pickup_longitude):.4f}",
            "destination": f"{float(req.destination_latitude):.4f}, {float(req.destination_longitude):.4f}",
            "pickup_label": getattr(req, "pickup_contact_name", None) or f"{float(req.pickup_latitude):.4f}, {float(req.pickup_longitude):.4f}",
            "destination_label": getattr(req, "delivery_contact_name", None) or f"{float(req.destination_latitude):.4f}, {float(req.destination_longitude):.4f}",
            "payload_weight_kg": payload_kg,
            "drone_code": assigned_drone.drone_code if assigned_drone else None,
            "route_id": valid_route.id if valid_route else None,
            "route_distance_km": dist_km,
            "failure_category": failure_category,
            "failure_label": cat_meta["label"],
            "failure_detail": failure_detail,
            "failure_timestamp": _fmt_dt(failure_ts),
            "recommended_action": cat_meta["recommended_action"],
            "recovery_status": recovery_status,
            "is_eligible": eligible,
            "requires_manual_intervention": manual_required,
            "retry_count": retry_count,
            "max_retries": max_retries,
            "last_retry_at": _fmt_dt(last_retry_at),
            "next_eligible_retry_at": _fmt_dt(next_eligible_retry_at),
            "has_valid_route": bool(valid_route),
            "original_failure_reason": original_failure.reason if original_failure else failure_detail,
            "recovered_previously": bool(recovered_events),
        }

    @classmethod
    def _scoped_requests(cls, user: User, request_ids: Optional[Sequence[int]] = None) -> List[DeliveryRequest]:
        query = DeliveryRequest.query
        if user.role == UserRole.REQUESTER.value:
            query = query.filter(DeliveryRequest.requester_id == user.id)
        if request_ids:
            clean_ids = [int(i) for i in request_ids if str(i).isdigit()]
            if not clean_ids:
                return []
            query = query.filter(DeliveryRequest.id.in_(clean_ids))
        return query.order_by(DeliveryRequest.id.asc()).all()

    @classmethod
    def get_recovery_dashboard_summary(cls, user: User) -> Dict[str, int]:
        """Compute live role-scoped recovery dashboard counts."""
        requests = cls._scoped_requests(user)
        summary = {
            "total_failed": 0,
            "recoverable": 0,
            "manual_intervention": 0,
            "retry_in_progress": 0,
            "successfully_recovered": 0,
            "unrecoverable_or_cancelled": 0,
            "max_retries": get_max_retry_attempts(),
        }
        for req in requests:
            if req.status in (RequestStatus.CANCELLED.value, RequestStatus.REJECTED.value):
                summary["unrecoverable_or_cancelled"] += 1
                continue

            is_failed, _ = _is_failed_delivery(req)
            if is_failed:
                summary["total_failed"] += 1
                diag = cls.diagnose_delivery(req)
                if diag["recovery_status"] == "RETRYING":
                    summary["retry_in_progress"] += 1
                if diag["requires_manual_intervention"]:
                    summary["manual_intervention"] += 1
                    if diag["failure_category"] == "DELIVERY_VALIDATION_FAILURE":
                        summary["unrecoverable_or_cancelled"] += 1
                elif diag["is_eligible"]:
                    summary["recoverable"] += 1
            else:
                has_recovered = (
                    RequestActivity.query
                    .filter_by(delivery_request_id=req.id, action="RECOVERY_RECOVERED")
                    .first()
                )
                if has_recovered:
                    summary["successfully_recovered"] += 1
        return summary

    @classmethod
    def build_recovery_preview(cls, user: User, request_ids: Optional[Sequence[int]] = None) -> Dict[str, Any]:
        """Build read-only preview for the Recover Failed Deliveries modal."""
        requests = cls._scoped_requests(user, request_ids=request_ids)
        items: List[Dict[str, Any]] = []
        counts = {
            "total_failed": 0,
            "recoverable": 0,
            "manual_intervention": 0,
            "weather_hold": 0,
            "available_drones": len(_find_available_drones()),
            "max_retries": get_max_retry_attempts(),
        }

        for req in requests:
            is_failed, _ = _is_failed_delivery(req)
            if not is_failed:
                continue
            diag = cls.diagnose_delivery(req)
            counts["total_failed"] += 1
            if diag["requires_manual_intervention"]:
                counts["manual_intervention"] += 1
            elif diag["failure_category"] == "WEATHER_RESTRICTION":
                counts["weather_hold"] += 1
            elif diag["is_eligible"]:
                counts["recoverable"] += 1
            items.append(diag)

        return {"summary": counts, "items": items}

    @classmethod
    def _regenerate_route(cls, req: DeliveryRequest) -> tuple[Optional[Route], Optional[str]]:
        """Generate a new feasible route without overwriting existing valid routes."""
        coords_ok, coord_err = _validate_coordinates(req)
        if not coords_ok:
            return None, coord_err

        weather = WeatherService.get_weather_for_request(req.id, require_weather=False)
        available = _find_available_drones()
        ref_drone = available[0] if available else (
            Drone.query.filter_by(is_decommissioned=False).order_by(Drone.maximum_payload_kg.desc()).first()
        )
        speed_kmh = float(ref_drone.cruise_speed_kmh) if ref_drone else 60.0
        max_payload = max(float(ref_drone.maximum_payload_kg), float(req.payload_weight_kg)) if ref_drone else max(5.0, float(req.payload_weight_kg))
        batt_cap = float(ref_drone.battery_capacity_wh) if ref_drone else 900.0

        opt = RouteOptimizer.optimize(
            pickup_lat=float(req.pickup_latitude),
            pickup_lng=float(req.pickup_longitude),
            dest_lat=float(req.destination_latitude),
            dest_lng=float(req.destination_longitude),
            payload_weight_kg=float(req.payload_weight_kg),
            drone_cruise_speed_kmh=speed_kmh,
            drone_max_payload_kg=max_payload,
            drone_battery_capacity_wh=batt_cap,
            drone_current_battery_wh=batt_cap,
            weather=weather,
            battery_reserve_margin=0.15,
            algorithm_name="RECOVERY_OPTIMIZED",
        )
        if not opt.is_feasible or not opt.selected_route:
            return None, opt.summary_message or "Route optimization failed to find a feasible corridor."

        route = _persist_route_from_candidate(req.id, opt)
        if not route:
            return None, "Failed persisting replacement route waypoints."
        return route, None

    @classmethod
    def execute_recovery(
        cls,
        action: str,
        user: User,
        request_ids: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        """Execute safe, idempotent, auditable recovery across failed deliveries."""
        if user.role not in (UserRole.ADMIN.value, UserRole.OPERATOR.value):
            raise PermissionError("Delivery recovery requires ADMIN or OPERATOR privileges.")

        act = str(action or "").strip().lower()
        if act not in VALID_RECOVERY_ACTIONS:
            raise ValueError(f"Unsupported recovery action '{action}'.")

        requests = cls._scoped_requests(user, request_ids=request_ids)
        counters = {
            "total_selected": len(requests),
            "processed": 0,
            "recovered": 0,
            "waiting_for_drone": 0,
            "still_failed": 0,
            "skipped": 0,
            "manual_intervention": 0,
        }
        report_items: List[Dict[str, Any]] = []
        max_retries = get_max_retry_attempts()

        for req in requests:
            ref = req.request_reference or f"REQ-{req.id}"
            try:
                is_failed, latest_asgn = _is_failed_delivery(req)
                if not is_failed:
                    counters["skipped"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "SKIPPED",
                        "recovery_status": "NONE",
                        "message": f"Not in Failed state (current: {req.status}).",
                    })
                    continue

                counters["processed"] += 1
                diag = cls.diagnose_delivery(req)
                _ensure_original_failure_logged(req, diag)

                # Refresh diagnosis ONLY — zero retry count increment, zero status mutation
                if act == "refresh_diagnosis":
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_DIAGNOSED",
                        to_status=req.status,
                        reason=f"Diagnosed {diag['failure_label']}: {diag['failure_detail']}",
                        user=user,
                        metadata={
                            "failure_category": diag["failure_category"],
                            "recommended_action": diag["recommended_action"],
                        },
                    )
                    db.session.commit()
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "DIAGNOSED",
                        "failure_category": diag["failure_category"],
                        "recovery_status": diag["recovery_status"],
                        "message": f"{diag['failure_label']} — {diag['recommended_action']}",
                    })
                    continue

                # Check retry limit & unrecoverable validation/conflict errors
                if diag["retry_count"] >= max_retries:
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_MANUAL_INTERVENTION",
                        to_status=req.status,
                        reason=f"Max retry limit ({max_retries}) reached. Manual intervention required.",
                        user=user,
                        metadata={"retry_count": diag["retry_count"], "failure_category": diag["failure_category"]},
                    )
                    db.session.commit()
                    counters["manual_intervention"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "MANUAL_INTERVENTION",
                        "recovery_status": "MANUAL_INTERVENTION",
                        "failure_category": diag["failure_category"],
                        "message": f"Retry limit ({max_retries}) reached. Manual review required.",
                    })
                    continue

                if diag["failure_category"] in ("DELIVERY_VALIDATION_FAILURE", "ASSIGNMENT_CONFLICT"):
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_MANUAL_INTERVENTION",
                        to_status=req.status,
                        reason=f"{diag['failure_label']}: {diag['failure_detail']}",
                        user=user,
                        metadata={"failure_category": diag["failure_category"]},
                    )
                    db.session.commit()
                    counters["manual_intervention"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "MANUAL_INTERVENTION",
                        "recovery_status": "MANUAL_INTERVENTION",
                        "failure_category": diag["failure_category"],
                        "message": diag["failure_detail"],
                    })
                    continue

                # Start retry attempt (persisted immediately & never overwritten!)
                attempt_num = diag["retry_count"] + 1
                _append_recovery_event(
                    req=req,
                    action="RECOVERY_RETRY_STARTED",
                    to_status=req.status,
                    reason=f"Retry attempt #{attempt_num}/{max_retries} ({act}) for {diag['failure_label']}.",
                    user=user,
                    metadata={
                        "attempt": attempt_num,
                        "action": act,
                        "failure_category": diag["failure_category"],
                    },
                )
                db.session.commit()

                # Weather safety gate: never override unsafe weather
                if diag["failure_category"] == "WEATHER_RESTRICTION":
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_WAITING_FOR_DRONE",
                        to_status=req.status,
                        reason="Held due to active weather safety restriction.",
                        user=user,
                        metadata={"failure_category": "WEATHER_RESTRICTION", "attempt": attempt_num},
                    )
                    db.session.commit()
                    counters["waiting_for_drone"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "WAITING_FOR_DRONE",
                        "recovery_status": "WAITING_FOR_DRONE",
                        "failure_category": "WEATHER_RESTRICTION",
                        "message": diag["failure_detail"],
                    })
                    continue

                # Step A: Ensure valid saved route exists (never overwrite valid existing route!)
                route = _get_valid_feasible_route(req.id)
                if not route or act == "retry_routes":
                    if not route:
                        old_route_id = diag.get("route_id")
                        new_route, r_err = cls._regenerate_route(req)
                        if not new_route:
                            db.session.rollback()
                            _append_recovery_event(
                                req=req,
                                action="RECOVERY_RETRY_FAILED",
                                to_status=req.status,
                                reason=f"Route regeneration failed: {r_err}",
                                user=user,
                                metadata={"failure_category": "ROUTE_OPTIMIZATION_FAILURE", "attempt": attempt_num},
                            )
                            db.session.commit()
                            counters["still_failed"] += 1
                            report_items.append({
                                "id": req.id,
                                "reference": ref,
                                "outcome": "STILL_FAILED",
                                "recovery_status": "FAILED",
                                "failure_category": "ROUTE_OPTIMIZATION_FAILURE",
                                "message": r_err or "Route regeneration failed.",
                            })
                            continue
                        route = new_route
                        _append_recovery_event(
                            req=req,
                            action="RECOVERY_ROUTE_REGENERATED",
                            to_status=req.status,
                            reason=f"Generated feasible replacement route #{route.id} ({float(route.estimated_distance_km):.2f} km).",
                            user=user,
                            metadata={"old_route_id": old_route_id, "new_route_id": route.id, "attempt": attempt_num},
                        )
                        db.session.commit()

                    if act == "retry_routes":
                        req.status = RequestStatus.ROUTE_CALCULATED.value
                        _append_recovery_event(
                            req=req,
                            action="RECOVERY_RECOVERED",
                            to_status=RequestStatus.ROUTE_CALCULATED.value,
                            reason=f"Route ready (#{route.id}); awaiting drone assignment.",
                            user=user,
                            metadata={"route_id": route.id, "attempt": attempt_num},
                        )
                        db.session.commit()
                        counters["waiting_for_drone"] += 1
                        report_items.append({
                            "id": req.id,
                            "reference": ref,
                            "outcome": "WAITING_FOR_DRONE",
                            "recovery_status": "WAITING_FOR_DRONE",
                            "route_id": route.id,
                            "message": f"Route #{route.id} ready; moved to Waiting for Drone.",
                        })
                        continue

                # Step B: Prevent conflicting active assignment (idempotency guard)
                existing_active = _get_active_assignment(req.id)
                if existing_active:
                    req.status = RequestStatus.ASSIGNED.value
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_RECOVERED",
                        to_status=RequestStatus.ASSIGNED.value,
                        reason=f"Existing active assignment #{existing_active.id} preserved.",
                        user=user,
                        metadata={"assignment_id": existing_active.id, "attempt": attempt_num},
                    )
                    db.session.commit()
                    counters["recovered"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "RECOVERED",
                        "recovery_status": "RECOVERED",
                        "message": f"Recovered using existing active assignment #{existing_active.id}.",
                    })
                    continue

                # Step C: Match suitable available drone (capacity + battery + availability)
                available_drones = _find_available_drones()
                best_drone, match_err = _pick_best_drone_for_request(req, route, available_drones)
                if not best_drone:
                    req.status = RequestStatus.ROUTE_CALCULATED.value
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_WAITING_FOR_DRONE",
                        to_status=RequestStatus.ROUTE_CALCULATED.value,
                        reason=f"Moved to Waiting for Drone: {match_err}",
                        user=user,
                        metadata={"route_id": route.id, "attempt": attempt_num, "reason": match_err},
                    )
                    db.session.commit()
                    counters["waiting_for_drone"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "WAITING_FOR_DRONE",
                        "recovery_status": "WAITING_FOR_DRONE",
                        "route_id": route.id,
                        "message": match_err or "Moved to Waiting for Drone.",
                    })
                    continue

                # Step D: Transition to ROUTE_CALCULATED (eligible for AssignmentService) and assign atomically
                prev_status = req.status
                req.status = RequestStatus.ROUTE_CALCULATED.value
                db.session.commit()

                asgn = AssignmentService.create_assignment(req.id, best_drone.id, route.id)
                _append_recovery_event(
                    req=req,
                    action="RECOVERY_DRONE_ASSIGNED",
                    from_status=prev_status,
                    to_status=RequestStatus.ASSIGNED.value,
                    reason=f"Reassigned drone {best_drone.drone_code} on route #{route.id} (assignment #{asgn.id}).",
                    user=user,
                    metadata={"drone_code": best_drone.drone_code, "route_id": route.id, "assignment_id": asgn.id, "attempt": attempt_num},
                )
                _append_recovery_event(
                    req=req,
                    action="RECOVERY_RECOVERED",
                    from_status=prev_status,
                    to_status=RequestStatus.ASSIGNED.value,
                    reason=f"Recovery succeeded on attempt #{attempt_num}; delivery now Drone Assigned (NOT Delivered).",
                    user=user,
                    metadata={"drone_code": best_drone.drone_code, "assignment_id": asgn.id, "attempt": attempt_num},
                )
                db.session.commit()
                counters["recovered"] += 1
                report_items.append({
                    "id": req.id,
                    "reference": ref,
                    "outcome": "RECOVERED",
                    "recovery_status": "RECOVERED",
                    "drone_code": best_drone.drone_code,
                    "route_id": route.id,
                    "assignment_id": asgn.id,
                    "message": f"Recovered! Assigned {best_drone.drone_code} on route #{route.id} (awaiting departure).",
                })

            except (ConflictingAssignmentError, InfeasibleAssignmentError, AssignmentServiceError) as exc:
                db.session.rollback()
                try:
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_RETRY_FAILED",
                        to_status=req.status,
                        reason=f"{type(exc).__name__}: {exc}",
                        user=user,
                        metadata={"error_type": type(exc).__name__},
                    )
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                counters["still_failed"] += 1
                report_items.append({
                    "id": req.id,
                    "reference": ref,
                    "outcome": "STILL_FAILED",
                    "recovery_status": "FAILED",
                    "message": f"{type(exc).__name__}: {exc}",
                })
            except Exception as exc:
                db.session.rollback()
                safe_type = type(exc).__name__
                try:
                    _append_recovery_event(
                        req=req,
                        action="RECOVERY_RETRY_FAILED",
                        to_status=req.status,
                        reason=f"Processing error ({safe_type}).",
                        user=user,
                        metadata={"error_type": safe_type},
                    )
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                counters["still_failed"] += 1
                report_items.append({
                    "id": req.id,
                    "reference": ref,
                    "outcome": "STILL_FAILED",
                    "recovery_status": "FAILED",
                    "message": f"Processing error ({safe_type}).",
                })

        return {
            "action": act,
            "executed_at": _fmt_dt(_now_utc()),
            "summary": counters,
            "items": report_items,
        }

    @classmethod
    def get_recovery_history(cls, request_id: int) -> List[Dict[str, Any]]:
        """Return chronological auditable recovery timeline for a delivery request."""
        activities = _get_recovery_activities(request_id)
        interesting = []
        for act in activities:
            if (
                act.action.startswith(RECOVERY_ACTION_PREFIX)
                or act.to_status in ("FAILED", RequestStatus.DELIVERED.value)
            ):
                interesting.append({
                    "id": act.id,
                    "action": act.action,
                    "from_status": act.from_status,
                    "to_status": act.to_status,
                    "actor_name": act.actor.full_name if act.actor else "System",
                    "actor_role": act.actor_role or "SYSTEM",
                    "reason": act.reason or "-",
                    "metadata": act.get_metadata(),
                    "created_at": _fmt_dt(act.created_at),
                })
        return interesting
