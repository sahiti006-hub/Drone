"""Centralized Delivery Status Organization & Safe Bulk Processing Service.

Integrates cleanly with existing DroneDispatch models and services:
- Reuses RouteOptimizer, AssignmentService, WeatherService, DeliveryRequest,
  Drone, DroneAssignment, Route, RouteWaypoint, SimulationRun.
- Zero new database tables and zero external database dependencies.
- Full compatibility with both SQLite and STORAGE_BACKEND=csv.
- Strict separation between simulated flight arrival and actual delivery completion:
  bulk operations NEVER mark a delivery as DELIVERED.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from app.extensions import db
from app.models.delivery_request import DeliveryRequest, RequestPriority, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.user import User, UserRole
from app.services.assignment_service import (
    AssignmentService,
    AssignmentServiceError,
    ConflictingAssignmentError,
    InfeasibleAssignmentError,
)
from app.services.route_optimizer import RouteOptimizer, haversine_distance
from app.services.weather_service import WeatherService

# 8 canonical operational status definitions (single source of truth)
OPERATIONAL_STATUS_DEFS: List[Dict[str, str]] = [
    {"key": "DELIVERED", "label": "Delivered", "description": "Successfully completed and confirmed", "tone": "success"},
    {"key": "IN_TRANSIT", "label": "In Transit", "description": "Drone departed; delivery actively progressing", "tone": "info"},
    {"key": "DRONE_ASSIGNED", "label": "Drone Assigned", "description": "Suitable drone assigned; awaiting departure", "tone": "wine"},
    {"key": "WAITING_FOR_DRONE", "label": "Waiting for Drone", "description": "Approved/routed; awaiting suitable drone", "tone": "warning"},
    {"key": "PENDING", "label": "Pending", "description": "Newly created; awaiting review or processing", "tone": "neutral"},
    {"key": "UNDER_REVIEW", "label": "Under Review", "description": "Evaluating feasibility, route, or weather", "tone": "review"},
    {"key": "CANCELLED", "label": "Cancelled", "description": "Delivery cancelled or rejected", "tone": "muted"},
    {"key": "FAILED", "label": "Failed", "description": "Delivery could not be completed", "tone": "danger"},
]

OPERATIONAL_STATUS_MAP: Dict[str, Dict[str, str]] = {
    item["key"]: item for item in OPERATIONAL_STATUS_DEFS
}

VALID_BULK_ACTIONS = frozenset({
    "process_all",
    "assign_drones",
    "generate_routes",
    "refresh_status",
})

_PRIORITY_RANK = {
    RequestPriority.CRITICAL.value: 1,
    RequestPriority.HIGH.value: 2,
    RequestPriority.MEDIUM.value: 3,
    RequestPriority.LOW.value: 4,
}


def classify_operational_status(
    db_status: str,
    assignment_status: Optional[str] = None,
    has_active_assignment: bool = False,
    has_valid_route: bool = False,
) -> str:
    """Deterministically map existing DB status + assignment state to one of the 8 operational statuses.

    Important: Simulation arrival NEVER promotes a delivery to DELIVERED.
    """
    st = str(db_status or "").strip().upper()
    asgn_st = str(assignment_status or "").strip().upper()

    if st == RequestStatus.DELIVERED.value:
        return "DELIVERED"

    if st in {RequestStatus.CANCELLED.value, RequestStatus.REJECTED.value}:
        return "CANCELLED"

    if st == "FAILED" or (asgn_st == AssignmentStatus.FAILED.value and st not in {RequestStatus.DELIVERED.value, RequestStatus.CANCELLED.value}):
        return "FAILED"

    if st in {
        RequestStatus.DISPATCHED.value,
        RequestStatus.IN_TRANSIT.value,
        RequestStatus.APPROACHING.value,
        RequestStatus.ARRIVED.value,
        RequestStatus.REROUTED.value,
        RequestStatus.DIVERTED.value,
    }:
        return "IN_TRANSIT"

    if st in {RequestStatus.ASSIGNED.value, RequestStatus.DRONE_ASSIGNED.value} or has_active_assignment:
        return "DRONE_ASSIGNED"

    if st in {
        RequestStatus.APPROVED.value,
        RequestStatus.CONFIRMED.value,
        RequestStatus.ROUTE_CALCULATED.value,
        RequestStatus.WEATHER_HOLD.value,
    }:
        return "WAITING_FOR_DRONE"

    if st in {
        RequestStatus.UNDER_REVIEW.value,
        RequestStatus.QUOTED.value,
        RequestStatus.EMERGENCY_REVIEW.value,
    }:
        return "UNDER_REVIEW"

    # Legacy PENDING / SUBMITTED without assignment
    if has_valid_route and st == RequestStatus.ROUTE_CALCULATED.value:
        return "WAITING_FOR_DRONE"

    return "PENDING"


def get_status_meta(op_status: str) -> Dict[str, str]:
    """Return display label, tone, and description for an operational status key."""
    return OPERATIONAL_STATUS_MAP.get(op_status, OPERATIONAL_STATUS_MAP["PENDING"])


def compute_status_summary(records: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Compute exact live counts for Total + all 8 operational status buckets."""
    summary = {"TOTAL": len(records)}
    for item in OPERATIONAL_STATUS_DEFS:
        summary[item["key"]] = 0
    for rec in records:
        key = rec.get("operational_status") or classify_operational_status(
            db_status=rec.get("status", ""),
            assignment_status=rec.get("assignment_status"),
            has_active_assignment=(rec.get("assignment_status") == AssignmentStatus.ACTIVE.value),
            has_valid_route=bool(rec.get("has_valid_route")),
        )
        if key in summary:
            summary[key] += 1
        else:
            summary["PENDING"] += 1
    return summary


def _validate_coordinates(req: DeliveryRequest) -> tuple[bool, Optional[str]]:
    """Validate pickup & destination coordinates are finite, in-range, and distinct."""
    try:
        plat = float(req.pickup_latitude)
        plon = float(req.pickup_longitude)
        dlat = float(req.destination_latitude)
        dlon = float(req.destination_longitude)
    except (TypeError, ValueError):
        return False, "Invalid or missing pickup/destination coordinates."

    if not (-90.0 <= plat <= 90.0 and -90.0 <= dlat <= 90.0):
        return False, "Latitude out of valid range (-90 to +90)."
    if not (-180.0 <= plon <= 180.0 and -180.0 <= dlon <= 180.0):
        return False, "Longitude out of valid range (-180 to +180)."
    if haversine_distance(plat, plon, dlat, dlon) < 0.05:
        return False, "Pickup and destination coordinates are too close (< 50 m)."
    return True, None


def _get_active_assignment(request_id: int) -> Optional[DroneAssignment]:
    return (
        DroneAssignment.query
        .filter_by(delivery_request_id=request_id, status=AssignmentStatus.ACTIVE.value)
        .order_by(DroneAssignment.id.desc())
        .first()
    )


def _get_valid_feasible_route(request_id: int) -> Optional[Route]:
    routes = (
        Route.query
        .filter_by(delivery_request_id=request_id, feasibility_status=FeasibilityStatus.FEASIBLE.value)
        .order_by(Route.route_score.asc().nullslast(), Route.id.asc())
        .all()
    )
    for r in routes:
        wps = RouteWaypoint.query.filter_by(route_id=r.id).all()
        if len(wps) >= 2:
            return r
    return None


def _find_available_drones() -> List[Drone]:
    """Return all active, available, non-decommissioned drones without an active assignment."""
    busy_drone_ids = {
        a.drone_id
        for a in DroneAssignment.query.filter_by(status=AssignmentStatus.ACTIVE.value).all()
    }
    candidates = (
        Drone.query
        .filter_by(is_decommissioned=False, status=DroneStatus.AVAILABLE.value)
        .order_by(Drone.current_battery_wh.desc(), Drone.maximum_payload_kg.asc())
        .all()
    )
    return [d for d in candidates if d.id not in busy_drone_ids]


def _pick_best_drone_for_request(
    req: DeliveryRequest,
    route: Route,
    available_drones: List[Drone],
    reserve_margin: float = 0.15,
) -> tuple[Optional[Drone], Optional[str]]:
    """Select the smallest-sufficient available drone with enough payload capacity and battery reserve."""
    if not available_drones:
        return None, "No available drones currently free for dispatch."

    payload_kg = float(req.payload_weight_kg)
    cap_ok = [d for d in available_drones if float(d.maximum_payload_kg) >= payload_kg]
    if not cap_ok:
        max_cap = max(float(d.maximum_payload_kg) for d in available_drones)
        return None, f"Insufficient drone capacity (cargo {payload_kg:.2f} kg > max available {max_cap:.2f} kg)."

    est_energy = float(route.estimated_energy_wh or 0.0)
    if est_energy <= 0.0:
        dist_km = haversine_distance(
            float(req.pickup_latitude), float(req.pickup_longitude),
            float(req.destination_latitude), float(req.destination_longitude),
        )
        est_energy = max(10.0, dist_km * 8.5)

    batt_ok = [
        d for d in cap_ok
        if float(d.current_battery_wh) >= est_energy + (float(d.battery_capacity_wh) * reserve_margin)
    ]
    if not batt_ok:
        return None, f"Insufficient battery reserve for estimated {est_energy:.1f} Wh mission energy."

    # Best fit: smallest adequate capacity first, then highest remaining battery
    batt_ok.sort(key=lambda d: (float(d.maximum_payload_kg), -float(d.current_battery_wh)))
    return batt_ok[0], None


def _persist_route_from_candidate(req_id: int, opt_result) -> Optional[Route]:
    """Persist the selected feasible Route and ordered RouteWaypoints without duplicates."""
    cand = opt_result.selected_route
    if not cand or not cand.is_feasible or not cand.waypoints or len(cand.waypoints) < 2:
        return None

    algo_label = f"{opt_result.algorithm_name}:{cand.corridor_name}"[:50]
    route = Route(
        delivery_request_id=req_id,
        algorithm_name=algo_label,
        estimated_distance_km=Decimal(f"{float(cand.distance_km):.3f}"),
        estimated_duration_minutes=Decimal(f"{float(cand.duration_minutes):.2f}"),
        estimated_energy_wh=Decimal(f"{float(cand.energy_wh):.2f}"),
        route_score=Decimal(f"{float(cand.objective_score or 0.0):.4f}"),
        feasibility_status=FeasibilityStatus.FEASIBLE.value,
    )
    db.session.add(route)
    db.session.flush()

    for idx, wp in enumerate(cand.waypoints):
        db.session.add(
            RouteWaypoint(
                route_id=route.id,
                sequence_number=idx,
                latitude=Decimal(f"{float(wp.latitude):.7f}"),
                longitude=Decimal(f"{float(wp.longitude):.7f}"),
                altitude_m=Decimal(f"{float(wp.altitude_m):.2f}"),
            )
        )
    return route


class DeliveryManagementService:
    """Safe, idempotent preview and bulk operations for the Track Deliveries console."""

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
        rows = query.all()
        # Deterministic priority-first triage ordering (CRITICAL -> HIGH -> MEDIUM -> LOW, oldest first)
        rows.sort(
            key=lambda r: (
                _PRIORITY_RANK.get(r.priority, 5),
                r.created_at or datetime.min.replace(tzinfo=timezone.utc),
                r.id,
            )
        )
        return rows

    @classmethod
    def build_bulk_preview(cls, user: User, request_ids: Optional[Sequence[int]] = None) -> Dict[str, Any]:
        """Read-only preview showing eligibility, status buckets, routes, and skip reasons."""
        requests = cls._scoped_requests(user, request_ids=request_ids)
        available_drones = _find_available_drones()

        counts = {
            "total_evaluated": len(requests),
            "total_eligible": 0,
            "awaiting_review": 0,
            "waiting_for_drone": 0,
            "already_assigned": 0,
            "with_valid_routes": 0,
            "missing_routes": 0,
            "cannot_process": 0,
            "available_drones": len(available_drones),
        }
        items: List[Dict[str, Any]] = []

        for req in requests:
            active_asgn = _get_active_assignment(req.id)
            valid_route = _get_valid_feasible_route(req.id)
            op_status = classify_operational_status(
                db_status=req.status,
                assignment_status=active_asgn.status if active_asgn else None,
                has_active_assignment=bool(active_asgn),
                has_valid_route=bool(valid_route),
            )

            coords_ok, coord_err = _validate_coordinates(req)
            weight_ok = float(req.payload_weight_kg or 0) > 0

            if valid_route:
                counts["with_valid_routes"] += 1
            elif op_status not in ("DELIVERED", "CANCELLED"):
                counts["missing_routes"] += 1

            eligible = False
            skip_reason = None

            if op_status in ("DELIVERED", "CANCELLED", "IN_TRANSIT", "FAILED"):
                skip_reason = f"Already in {get_status_meta(op_status)['label']} state."
                counts["cannot_process"] += 1
            elif active_asgn or op_status == "DRONE_ASSIGNED":
                counts["already_assigned"] += 1
                skip_reason = "Already has an active drone assignment."
            elif not coords_ok:
                skip_reason = coord_err
                counts["cannot_process"] += 1
            elif not weight_ok:
                skip_reason = "Payload weight must be greater than 0 kg."
                counts["cannot_process"] += 1
            else:
                eligible = True
                counts["total_eligible"] += 1
                if op_status in ("PENDING", "UNDER_REVIEW"):
                    counts["awaiting_review"] += 1
                if op_status == "WAITING_FOR_DRONE":
                    counts["waiting_for_drone"] += 1

            items.append({
                "id": req.id,
                "reference": req.request_reference or f"REQ-{req.id}",
                "priority": req.priority,
                "payload_weight_kg": float(req.payload_weight_kg),
                "db_status": req.status,
                "operational_status": op_status,
                "operational_label": get_status_meta(op_status)["label"],
                "has_assignment": bool(active_asgn),
                "has_valid_route": bool(valid_route),
                "eligible": eligible,
                "skip_reason": skip_reason,
            })

        return {"summary": counts, "items": items}

    @classmethod
    def _ensure_route_for_request(
        cls,
        req: DeliveryRequest,
        drone_pool: List[Drone],
    ) -> tuple[Optional[Route], bool, Optional[str]]:
        """Return (route, created_new, error_message). Never overwrites existing valid routes."""
        existing = _get_valid_feasible_route(req.id)
        if existing:
            return existing, False, None

        coords_ok, coord_err = _validate_coordinates(req)
        if not coords_ok:
            return None, False, coord_err

        weather = WeatherService.get_weather_for_request(req.id, require_weather=False)
        # Use best available drone spec for planning, else standard fleet profile
        ref_drone = drone_pool[0] if drone_pool else (
            Drone.query.filter_by(is_decommissioned=False).order_by(Drone.maximum_payload_kg.desc()).first()
        )
        if ref_drone:
            speed_kmh = float(ref_drone.cruise_speed_kmh)
            max_payload = max(float(ref_drone.maximum_payload_kg), float(req.payload_weight_kg))
            batt_cap = float(ref_drone.battery_capacity_wh)
            curr_batt = float(ref_drone.battery_capacity_wh)  # Planning baseline; real check happens at assignment
        else:
            speed_kmh, max_payload, batt_cap, curr_batt = 60.0, max(5.0, float(req.payload_weight_kg)), 900.0, 900.0

        opt = RouteOptimizer.optimize(
            pickup_lat=float(req.pickup_latitude),
            pickup_lng=float(req.pickup_longitude),
            dest_lat=float(req.destination_latitude),
            dest_lng=float(req.destination_longitude),
            payload_weight_kg=float(req.payload_weight_kg),
            drone_cruise_speed_kmh=speed_kmh,
            drone_max_payload_kg=max_payload,
            drone_battery_capacity_wh=batt_cap,
            drone_current_battery_wh=curr_batt,
            weather=weather,
            battery_reserve_margin=0.15,
            algorithm_name="BULK_MULTI_OBJECTIVE",
        )
        if not opt.is_feasible or not opt.selected_route:
            return None, False, opt.summary_message or "No feasible route could be generated."

        route = _persist_route_from_candidate(req.id, opt)
        if not route:
            return None, False, "Failed to save generated route waypoints."
        return route, True, None

    @classmethod
    def execute_bulk_action(
        cls,
        action: str,
        user: User,
        request_ids: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        """Safely execute an idempotent bulk operation one delivery at a time."""
        if user.role not in (UserRole.ADMIN.value, UserRole.OPERATOR.value):
            raise PermissionError("Bulk delivery processing requires ADMIN or OPERATOR privileges.")

        act = str(action or "").strip().lower()
        if act not in VALID_BULK_ACTIONS:
            raise ValueError(f"Unsupported bulk action '{action}'.")

        requests = cls._scoped_requests(user, request_ids=request_ids)
        seen_ids: set[int] = set()
        counters = {
            "processed": 0,
            "successful": 0,
            "waiting_for_drone": 0,
            "failed": 0,
            "skipped": 0,
        }
        report_items: List[Dict[str, Any]] = []

        for req in requests:
            if req.id in seen_ids:
                continue
            seen_ids.add(req.id)
            counters["processed"] += 1

            ref = req.request_reference or f"REQ-{req.id}"
            try:
                active_asgn = _get_active_assignment(req.id)
                current_op = classify_operational_status(
                    db_status=req.status,
                    assignment_status=active_asgn.status if active_asgn else None,
                    has_active_assignment=bool(active_asgn),
                    has_valid_route=bool(_get_valid_feasible_route(req.id)),
                )

                # Terminal / in-transit deliveries are never modified by bulk processing
                if act != "refresh_status" and current_op in ("DELIVERED", "CANCELLED", "IN_TRANSIT", "FAILED"):
                    counters["skipped"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "SKIPPED",
                        "operational_status": current_op,
                        "message": f"Skipped: already {get_status_meta(current_op)['label']}.",
                    })
                    continue

                if act == "refresh_status":
                    route = _get_valid_feasible_route(req.id)
                    if current_op not in ("DELIVERED", "CANCELLED", "IN_TRANSIT", "FAILED"):
                        if active_asgn and req.status in (RequestStatus.PENDING.value, RequestStatus.ROUTE_CALCULATED.value):
                            req.status = RequestStatus.ASSIGNED.value
                            db.session.commit()
                        elif not active_asgn and route and req.status == RequestStatus.PENDING.value:
                            req.status = RequestStatus.ROUTE_CALCULATED.value
                            db.session.commit()
                    refreshed_op = classify_operational_status(
                        db_status=req.status,
                        assignment_status=active_asgn.status if active_asgn else None,
                        has_active_assignment=bool(active_asgn),
                        has_valid_route=bool(route),
                    )
                    counters["successful"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "SUCCESS",
                        "operational_status": refreshed_op,
                        "message": f"Status verified as {get_status_meta(refreshed_op)['label']}.",
                    })
                    continue

                if act == "generate_routes":
                    existing_route = _get_valid_feasible_route(req.id)
                    if existing_route:
                        counters["skipped"] += 1
                        report_items.append({
                            "id": req.id,
                            "reference": ref,
                            "outcome": "SKIPPED",
                            "operational_status": current_op,
                            "route_id": existing_route.id,
                            "message": f"Valid saved route (#{existing_route.id}) preserved.",
                        })
                        continue

                    route, created, r_err = cls._ensure_route_for_request(req, _find_available_drones())
                    if not route:
                        db.session.rollback()
                        counters["failed"] += 1
                        report_items.append({
                            "id": req.id,
                            "reference": ref,
                            "outcome": "FAILED",
                            "operational_status": current_op,
                            "message": r_err or "Route generation failed.",
                        })
                        continue

                    if not active_asgn and req.status in (RequestStatus.PENDING.value, RequestStatus.UNDER_REVIEW.value, RequestStatus.SUBMITTED.value):
                        req.status = RequestStatus.ROUTE_CALCULATED.value
                    db.session.commit()
                    new_op = classify_operational_status(
                        db_status=req.status,
                        has_active_assignment=bool(active_asgn),
                        has_valid_route=True,
                    )
                    counters["successful"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "SUCCESS",
                        "operational_status": new_op,
                        "route_id": route.id,
                        "message": f"Generated feasible route (#{route.id}, {float(route.estimated_distance_km):.2f} km).",
                    })
                    continue

                # process_all OR assign_drones
                if active_asgn:
                    counters["skipped"] += 1
                    drone_obj = db.session.get(Drone, active_asgn.drone_id)
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "SKIPPED",
                        "operational_status": "DRONE_ASSIGNED",
                        "drone_code": drone_obj.drone_code if drone_obj else None,
                        "message": "Already assigned to an active drone.",
                    })
                    continue

                coords_ok, coord_err = _validate_coordinates(req)
                if not coords_ok:
                    counters["failed"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "FAILED",
                        "operational_status": current_op,
                        "message": coord_err,
                    })
                    continue

                if float(req.payload_weight_kg or 0) <= 0:
                    counters["failed"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "FAILED",
                        "operational_status": current_op,
                        "message": "Payload weight must be greater than zero.",
                    })
                    continue

                # Weather check (only blocks when a saved snapshot indicates severe hazard)
                weather = WeatherService.get_weather_for_request(req.id, require_weather=False)
                if (
                    weather.wind_speed_mps > WeatherService.DEFAULT_MAX_WIND_SPEED_MPS
                    or weather.visibility_km < WeatherService.DEFAULT_MIN_VISIBILITY_KM
                    or weather.precipitation_mmh > WeatherService.DEFAULT_MAX_PRECIPITATION_MMH
                ):
                    counters["waiting_for_drone"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "WAITING_FOR_DRONE",
                        "operational_status": "WAITING_FOR_DRONE",
                        "message": f"Weather safety restriction ({weather.weather_summary}). Held for clearance.",
                    })
                    continue

                # Ensure route exists (for assign_drones, require existing route; for process_all, generate missing!)
                route = _get_valid_feasible_route(req.id)
                if not route and act == "process_all":
                    route, _created, r_err = cls._ensure_route_for_request(req, _find_available_drones())
                    if not route:
                        db.session.rollback()
                        counters["failed"] += 1
                        report_items.append({
                            "id": req.id,
                            "reference": ref,
                            "outcome": "FAILED",
                            "operational_status": current_op,
                            "message": r_err or "Could not generate feasible route.",
                        })
                        continue
                    req.status = RequestStatus.ROUTE_CALCULATED.value
                    db.session.commit()
                elif not route:
                    counters["failed"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "FAILED",
                        "operational_status": current_op,
                        "message": "No valid saved route. Run Generate Missing Routes or Process All Eligible first.",
                    })
                    continue

                # Match best available drone respecting capacity, battery reserve, and no double assignment
                available_drones = _find_available_drones()
                best_drone, match_err = _pick_best_drone_for_request(req, route, available_drones)
                if not best_drone:
                    if req.status in (RequestStatus.PENDING.value, RequestStatus.UNDER_REVIEW.value, RequestStatus.SUBMITTED.value):
                        req.status = RequestStatus.ROUTE_CALCULATED.value
                        db.session.commit()
                    counters["waiting_for_drone"] += 1
                    report_items.append({
                        "id": req.id,
                        "reference": ref,
                        "outcome": "WAITING_FOR_DRONE",
                        "operational_status": "WAITING_FOR_DRONE",
                        "route_id": route.id,
                        "message": match_err or "No suitable drone available.",
                    })
                    continue

                # Ensure request status is eligible for AssignmentService.create_assignment
                if req.status not in (RequestStatus.PENDING.value, RequestStatus.ROUTE_CALCULATED.value):
                    req.status = RequestStatus.ROUTE_CALCULATED.value
                    db.session.commit()

                asgn = AssignmentService.create_assignment(req.id, best_drone.id, route.id)
                counters["successful"] += 1
                report_items.append({
                    "id": req.id,
                    "reference": ref,
                    "outcome": "SUCCESS",
                    "operational_status": "DRONE_ASSIGNED",
                    "assignment_id": asgn.id,
                    "drone_code": best_drone.drone_code,
                    "route_id": route.id,
                    "message": f"Assigned {best_drone.drone_code} on route #{route.id}.",
                })

            except (ConflictingAssignmentError, InfeasibleAssignmentError, AssignmentServiceError) as exc:
                db.session.rollback()
                counters["failed"] += 1
                report_items.append({
                    "id": req.id,
                    "reference": ref,
                    "outcome": "FAILED",
                    "operational_status": classify_operational_status(db_status=req.status),
                    "message": str(exc),
                })
            except Exception as exc:
                db.session.rollback()
                counters["failed"] += 1
                report_items.append({
                    "id": req.id,
                    "reference": ref,
                    "outcome": "FAILED",
                    "operational_status": classify_operational_status(db_status=req.status),
                    "message": f"Processing error: {exc}",
                })

        return {
            "action": act,
            "executed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "summary": counters,
            "items": report_items,
        }
