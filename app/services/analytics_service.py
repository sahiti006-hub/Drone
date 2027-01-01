"""Analytics, metrics aggregation, and performance evaluation service.

Leverages Pandas for statistical analysis, algorithmic benchmarking,
and scenario comparisons while maintaining the database as the authoritative
source for all operational records.
"""

import csv
import io
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy import func

from app.extensions import db
from app.models.analysis_log import AnalysisLog, EvaluationStatus
from app.models.delivery_request import (
    DeliveryRequest,
    EmergencyType,
    RequestPriority,
    RequestStatus,
)
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.simulation_run import SimulationRun, SimulationStatus
from app.models.user import User, UserRole


class AnalyticsService:
    """Provides role-aware operational statistics, delivery tracking, and algorithmic benchmarking."""

    @classmethod
    def get_dashboard_metrics(cls, user: User) -> Dict[str, Any]:
        """Calculates system-wide or role-scoped operational metrics.

        Rule Definitions:
        - Total Delivery Requests: Count of requests (scoped to user.id if REQUESTER).
        - Pending Requests: Requests in PENDING or ROUTE_CALCULATED status.
        - Assigned Deliveries: Requests in ASSIGNED or with an ACTIVE assignment.
        - Active Simulations: Simulations in RUNNING or PAUSED status.
        - Completed Deliveries: Requests in DELIVERED status.
        - Cancelled or Failed Deliveries: Requests in CANCELLED/REJECTED or assignments ABORTED/FAILED.
        - Available Drones: Active, non-decommissioned drones in AVAILABLE status.
        - Drones In Transit: Drones currently in IN_TRANSIT status.
        - Drones In Maintenance: Drones currently in MAINTENANCE status.
        - Infeasible Route Attempts: Routes flagged with INFEASIBLE status.
        - Fleet Utilization Rate: (Drones in transit / Total active drones) * 100.
        - Mission Success Rate: (Completed deliveries / Total completed+failed) * 100.
        """
        is_requester = (user.role == UserRole.REQUESTER.value)

        # Base delivery request query
        req_query = DeliveryRequest.query
        if is_requester:
            req_query = req_query.filter_by(requester_id=user.id)

        total_requests = req_query.count()

        pending_requests = req_query.filter(
            DeliveryRequest.status.in_([
                RequestStatus.PENDING.value,
                RequestStatus.ROUTE_CALCULATED.value,
            ])
        ).count()

        assigned_deliveries = req_query.filter_by(
            status=RequestStatus.ASSIGNED.value
        ).count()

        completed_deliveries = req_query.filter_by(
            status=RequestStatus.DELIVERED.value
        ).count()

        cancelled_or_failed = req_query.filter(
            DeliveryRequest.status.in_([
                RequestStatus.CANCELLED.value,
                RequestStatus.REJECTED.value,
            ])
        ).count()

        # Active simulations query
        sim_query = SimulationRun.query.filter(
            SimulationRun.status.in_([
                SimulationStatus.RUNNING.value,
                SimulationStatus.PAUSED.value,
            ])
        )
        if is_requester:
            sim_query = sim_query.join(DroneAssignment).join(DeliveryRequest).filter(
                DeliveryRequest.requester_id == user.id
            )
        active_simulations = sim_query.count()

        # Drones metrics (System-wide asset oversight for Admin/Operator, context for Requester)
        total_active_drones = Drone.query.filter_by(is_decommissioned=False).count()
        available_drones = Drone.query.filter_by(
            status=DroneStatus.AVAILABLE.value,
            is_decommissioned=False,
        ).count()
        in_transit_drones = Drone.query.filter_by(
            status=DroneStatus.IN_TRANSIT.value,
            is_decommissioned=False,
        ).count()
        maintenance_drones = Drone.query.filter_by(
            status=DroneStatus.MAINTENANCE.value,
            is_decommissioned=False,
        ).count()
        charging_drones = Drone.query.filter_by(
            status=DroneStatus.CHARGING.value,
            is_decommissioned=False,
        ).count()

        # Route feasibility count
        route_query = Route.query
        if is_requester:
            route_query = route_query.join(DeliveryRequest).filter(
                DeliveryRequest.requester_id == user.id
            )
        infeasible_routes_count = route_query.filter(
            Route.feasibility_status == FeasibilityStatus.INFEASIBLE.value
        ).count()
        feasible_routes_count = route_query.filter(
            Route.feasibility_status == FeasibilityStatus.FEASIBLE.value
        ).count()

        # Safe percentage calculations (Preventing division by zero)
        fleet_utilization_pct = (
            round((in_transit_drones / total_active_drones) * 100.0, 1)
            if total_active_drones > 0
            else 0.0
        )

        closed_missions = completed_deliveries + cancelled_or_failed
        delivery_success_pct = (
            round((completed_deliveries / closed_missions) * 100.0, 1)
            if closed_missions > 0
            else 0.0
        )

        return {
            "total_requests": total_requests,
            "pending_requests": pending_requests,
            "assigned_deliveries": assigned_deliveries,
            "active_simulations": active_simulations,
            "completed_deliveries": completed_deliveries,
            "cancelled_or_failed_deliveries": cancelled_or_failed,
            "available_drones": available_drones,
            "in_transit_drones": in_transit_drones,
            "maintenance_drones": maintenance_drones,
            "charging_drones": charging_drones,
            "total_active_drones": total_active_drones,
            "infeasible_routes_count": infeasible_routes_count,
            "feasible_routes_count": feasible_routes_count,
            "fleet_utilization_pct": fleet_utilization_pct,
            "delivery_success_pct": delivery_success_pct,
        }

    @staticmethod
    def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        """Compute great-circle distance between two coordinates in kilometres."""
        earth_radius_km = 6371.0
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlambda = math.radians(lon2 - lon1)
        a = (
            math.sin(dphi / 2.0) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
        )
        return 2.0 * earth_radius_km * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))

    @classmethod
    def _select_best_route_for_request(
        cls,
        request_id: int,
        assignment: Optional[DroneAssignment] = None,
    ) -> Optional[Route]:
        """Select the assigned route first, then best feasible route, else any route with waypoints."""
        if assignment and assignment.route_id:
            assigned_route = db.session.get(Route, assignment.route_id)
            if assigned_route:
                return assigned_route

        feasible_route = (
            Route.query
            .filter_by(delivery_request_id=request_id, feasibility_status=FeasibilityStatus.FEASIBLE.value)
            .order_by(Route.route_score.asc().nullslast())
            .first()
        )
        if feasible_route:
            return feasible_route

        return (
            Route.query
            .filter_by(delivery_request_id=request_id)
            .order_by(Route.id.desc())
            .first()
        )

    @staticmethod
    def _known_landmark_name(lat: float, lon: float) -> Optional[str]:
        """Return human-readable landmark name for recognized Vizag demonstration coordinates."""
        known = (
            (17.7422700, 83.3356900, "MVP Colony"),
            (17.7197570, 83.3162530, "Siripuram"),
            (17.7123800, 83.3030000, "Jagadamba Junction"),
            (17.7221000, 83.2897000, "Visakhapatnam Railway Station"),
        )
        for k_lat, k_lon, label in known:
            if abs(lat - k_lat) < 0.0005 and abs(lon - k_lon) < 0.0005:
                return label
        return None

    @classmethod
    def _compute_route_waypoints_and_distance(cls, route: Optional[Route]) -> tuple[List[Dict[str, Any]], float]:
        """Return ordered waypoint dicts and authoritative Haversine path length in km."""
        if not route:
            return [], 0.0

        wps = (
            RouteWaypoint.query
            .filter_by(route_id=route.id)
            .order_by(RouteWaypoint.sequence_number.asc())
            .all()
        )
        waypoints_data: List[Dict[str, Any]] = []
        total_km = 0.0
        for idx, wp in enumerate(wps):
            lat = float(wp.latitude)
            lon = float(wp.longitude)
            alt = float(wp.altitude_m) if wp.altitude_m is not None else 50.0
            waypoints_data.append({
                "sequence_number": int(wp.sequence_number),
                "latitude": lat,
                "longitude": lon,
                "altitude_m": alt,
                "name": cls._known_landmark_name(lat, lon),
            })
            if idx > 0:
                prev = waypoints_data[idx - 1]
                total_km += cls._haversine_km(prev["latitude"], prev["longitude"], lat, lon)
        return waypoints_data, round(total_km, 3)

    @classmethod
    def get_live_tracking_payload(cls, user: User, request_id: int) -> Dict[str, Any]:
        """Build a strictly read-only tracking payload for live client-side flight simulation.

        Raises:
            LookupError: When the delivery request does not exist.
            PermissionError: When a REQUESTER tries to view another user's delivery.
        """
        req = db.session.get(DeliveryRequest, request_id)
        if not req:
            raise LookupError(f"Delivery request #{request_id} not found.")

        is_demo_vizag = getattr(req, "request_reference", None) == "DEMO-VIZAG-001"
        if user.role == UserRole.REQUESTER.value and req.requester_id != user.id:
            if not (getattr(user, "is_public_demo", False) and is_demo_vizag):
                raise PermissionError("You do not have permission to track this delivery.")

        assignment = (
            DroneAssignment.query
            .filter_by(delivery_request_id=req.id)
            .order_by(DroneAssignment.id.desc())
            .first()
        )
        drone = db.session.get(Drone, assignment.drone_id) if (assignment and assignment.drone_id) else None
        route = cls._select_best_route_for_request(req.id, assignment=assignment)
        waypoints, path_distance_km = cls._compute_route_waypoints_and_distance(route)

        active_sim = None
        if assignment:
            active_sim = (
                SimulationRun.query
                .filter_by(assignment_id=assignment.id)
                .order_by(SimulationRun.id.desc())
                .first()
            )

        # Resolve operator label honestly without inventing fake names
        operator_name = "Operations Control"
        if getattr(req, "pickup_contact_name", None) and assignment:
            operator_name = "Assigned Dispatch Operator"
        if not assignment:
            operator_name = "Unassigned"

        # Determine trackability without silently inventing straight lines
        has_valid_route = len(waypoints) >= 2 and path_distance_km > 0.001
        if not assignment and not has_valid_route:
            trackable_status = "NO_ASSIGNMENT_OR_ROUTE"
            trackable_message = "No drone assignment or valid saved route waypoints exist for this delivery."
        elif not assignment:
            trackable_status = "NO_ASSIGNMENT"
            trackable_message = "No drone is assigned to this delivery yet. Route preview is shown using saved waypoints."
        elif not route:
            trackable_status = "NO_ROUTE"
            trackable_message = "No saved flight route was found for this delivery."
        elif not has_valid_route:
            trackable_status = "INVALID_ROUTE"
            trackable_message = "Saved route does not contain at least 2 distinct waypoints for simulation."
        else:
            trackable_status = "READY"
            trackable_message = "Ready for live flight simulation along saved route waypoints."

        cruise_speed_kmh = float(drone.cruise_speed_kmh) if (drone and drone.cruise_speed_kmh) else 60.0
        est_duration_min = round((path_distance_km / cruise_speed_kmh) * 60.0, 2) if (has_valid_route and cruise_speed_kmh > 0) else 0.0

        pickup_lat = float(req.pickup_latitude)
        pickup_lon = float(req.pickup_longitude)
        dest_lat = float(req.destination_latitude)
        dest_lon = float(req.destination_longitude)

        pickup_label = (
            getattr(req, "pickup_contact_name", None)
            or cls._known_landmark_name(pickup_lat, pickup_lon)
            or f"{pickup_lat:.5f}, {pickup_lon:.5f}"
        )
        dest_label = (
            getattr(req, "delivery_contact_name", None)
            or cls._known_landmark_name(dest_lat, dest_lon)
            or f"{dest_lat:.5f}, {dest_lon:.5f}"
        )

        # Honest region label derived from actual coordinates
        if 17.5 <= pickup_lat <= 17.95 and 83.0 <= pickup_lon <= 83.5:
            region_label = "Visakhapatnam, Andhra Pradesh"
        elif 12.7 <= pickup_lat <= 13.3 and 77.3 <= pickup_lon <= 77.9:
            region_label = "Bengaluru, Karnataka"
        elif 17.1 <= pickup_lat <= 17.7 and 78.1 <= pickup_lon <= 78.8:
            region_label = "Hyderabad, Telangana"
        else:
            region_label = "Simulated Airspace Corridor"

        # Reuse existing WeatherService / WeatherSnapshot without inventing live observations
        from app.models.weather_snapshot import WeatherSnapshot, WeatherDataSource
        from app.models.weather_intelligence import WeatherAlert
        from app.services.weather_service import WeatherService

        snap = (
            WeatherSnapshot.query
            .filter_by(delivery_request_id=req.id)
            .order_by(WeatherSnapshot.captured_at.desc())
            .first()
        )
        from app.models.drone_booking import DroneBooking

        booking_row = (
            DroneBooking.query
            .filter_by(delivery_request_id=req.id)
            .order_by(DroneBooking.id.desc())
            .first()
        )
        alerts_rows = []
        if active_sim:
            alerts_rows.extend(
                WeatherAlert.query
                .filter_by(simulation_run_id=active_sim.id)
                .order_by(WeatherAlert.id.desc())
                .limit(5)
                .all()
            )
        if booking_row:
            alerts_rows.extend(
                WeatherAlert.query
                .filter_by(booking_id=booking_row.id)
                .order_by(WeatherAlert.id.desc())
                .limit(5)
                .all()
            )
        if snap:
            wind_mps = float(snap.wind_speed)
            precip_mmh = float(snap.precipitation)
            vis_km = float(snap.visibility)
            is_sim_weather = (snap.simulated_or_live == WeatherDataSource.SIMULATED.value)
            weather_info = {
                "has_saved_snapshot": True,
                "is_simulated": is_sim_weather,
                "source_label": "Saved Snapshot (SIMULATED)" if is_sim_weather else "Saved Snapshot (LIVE)",
                "wind_speed_mps": round(wind_mps, 2),
                "wind_speed_kmh": round(wind_mps * 3.6, 1),
                "wind_direction": None,
                "precipitation_mmh": round(precip_mmh, 2),
                "visibility_km": round(vis_km, 2),
                "summary": snap.weather_summary,
                "captured_at": snap.captured_at.strftime("%Y-%m-%d %H:%M UTC") if snap.captured_at else None,
            }
        else:
            weather_info = {
                "has_saved_snapshot": False,
                "is_simulated": True,
                "source_label": "No Live Observation (Sim Baseline)",
                "wind_speed_mps": 3.0,
                "wind_speed_kmh": 10.8,
                "wind_direction": None,
                "precipitation_mmh": 0.0,
                "visibility_km": 10.0,
                "summary": "No weather snapshot stored for this delivery; using standard simulation baseline.",
                "captured_at": None,
            }

        max_wind = WeatherService.DEFAULT_MAX_WIND_SPEED_MPS
        min_vis = WeatherService.DEFAULT_MIN_VISIBILITY_KM
        max_precip = WeatherService.DEFAULT_MAX_PRECIPITATION_MMH
        if (
            weather_info["wind_speed_mps"] > max_wind
            or weather_info["visibility_km"] < min_vis
            or weather_info["precipitation_mmh"] > max_precip
        ):
            weather_safety = "HAZARD"
        elif (
            weather_info["wind_speed_mps"] > max_wind * 0.7
            or weather_info["visibility_km"] < min_vis * 1.5
            or weather_info["precipitation_mmh"] > max_precip * 0.5
        ):
            weather_safety = "CAUTION"
        else:
            weather_safety = "SAFE"

        weather_info.update({
            "max_wind_threshold_mps": max_wind,
            "min_visibility_km": min_vis,
            "max_precipitation_mmh": max_precip,
            "safety_status": weather_safety,
            "alerts": [
                {
                    "severity": a.alert_level,
                    "message": a.warning_description,
                }
                for a in alerts_rows[:5]
            ],
        })

        return {
            "read_only_simulation": True,
            "is_developer": (user.role == "DEVELOPER"),
            "region_label": region_label,
            "delivery": {
                "id": req.id,
                "reference": req.request_reference or f"REQ-{req.id}",
                "status": req.status,
                "priority": req.priority,
                "emergency_type": req.emergency_type,
                "cargo_category": getattr(req, "custom_item_name", None) or req.emergency_type,
                "payload_weight_kg": float(req.payload_weight_kg),
                "direction": getattr(req, "delivery_direction", "SEND") or "SEND",
                "requester_name": req.requester.full_name if req.requester else "Unknown",
                "description": req.description or "No description provided",
                "created_at": req.created_at.strftime("%Y-%m-%d %H:%M UTC") if req.created_at else "-",
                "pickup": {
                    "label": pickup_label,
                    "latitude": pickup_lat,
                    "longitude": pickup_lon,
                },
                "destination": {
                    "label": dest_label,
                    "latitude": dest_lat,
                    "longitude": dest_lon,
                },
            },
            "assignment": {
                "id": assignment.id,
                "status": assignment.status,
                "operator_name": operator_name,
                "assigned_at": assignment.assigned_at.strftime("%Y-%m-%d %H:%M UTC") if assignment.assigned_at else None,
            } if assignment else None,
            "drone": {
                "id": drone.id,
                "drone_code": drone.drone_code,
                "model_name": drone.model_name,
                "cruise_speed_kmh": cruise_speed_kmh,
                "maximum_payload_kg": float(drone.maximum_payload_kg),
                "battery_capacity_wh": float(drone.battery_capacity_wh),
                "current_battery_wh": float(drone.current_battery_wh),
                "battery_percentage": drone.battery_percentage,
                "status": drone.status,
            } if drone else None,
            "route": {
                "id": route.id,
                "algorithm_name": route.algorithm_name,
                "feasibility_status": route.feasibility_status,
                "stored_distance_km": float(route.estimated_distance_km),
                "route_distance_km": path_distance_km,
                "estimated_duration_min": est_duration_min,
                "estimated_energy_wh": float(route.estimated_energy_wh),
                "waypoint_count": len(waypoints),
                "waypoints": waypoints,
            } if route else None,
            "simulation_record": {
                "id": active_sim.id,
                "status": active_sim.status,
                "progress_percent": float(active_sim.current_progress_percent or 0.0),
            } if active_sim else None,
            "has_valid_route": has_valid_route,
            "can_simulate": has_valid_route and bool(drone),
            "trackable_status": trackable_status,
            "trackable_message": trackable_message,
            "effective_speed_kmh": cruise_speed_kmh,
            "weather": weather_info,
        }

    @classmethod
    def get_delivery_monitoring_data(
        cls,
        user: User,
        status_filter: Optional[str] = None,
        priority_filter: Optional[str] = None,
        emergency_type_filter: Optional[str] = None,
        search_query: Optional[str] = None,
        sort_by: str = "created_desc",
    ) -> List[Dict[str, Any]]:
        """Returns delivery records with live assignment, drone, route, and simulation status.

        Enforces strict role-based scoping: Requesters see only their own requests.
        """
        query = DeliveryRequest.query

        if user.role == UserRole.REQUESTER.value:
            if getattr(user, "is_public_demo", False):
                query = query.filter(
                    db.or_(
                        DeliveryRequest.requester_id == user.id,
                        DeliveryRequest.request_reference == "DEMO-VIZAG-001",
                    )
                )
            else:
                query = query.filter(DeliveryRequest.requester_id == user.id)

        # Filters
        if status_filter and status_filter.upper() != "ALL":
            query = query.filter(DeliveryRequest.status == status_filter.strip().upper())

        if priority_filter and priority_filter.upper() != "ALL":
            query = query.filter(DeliveryRequest.priority == priority_filter.strip().upper())

        if emergency_type_filter and emergency_type_filter.upper() != "ALL":
            query = query.filter(DeliveryRequest.emergency_type == emergency_type_filter.strip().upper())

        if search_query:
            term = f"%{search_query.strip()}%"
            query = query.filter(
                (DeliveryRequest.emergency_type.ilike(term))
                | (DeliveryRequest.description.ilike(term))
                | (db.cast(DeliveryRequest.id, db.String).like(term.replace("#", "")))
            )

        # Sorting
        if sort_by == "created_asc":
            query = query.order_by(DeliveryRequest.created_at.asc())
        elif sort_by == "priority_desc":
            # Priority triage ordering: CRITICAL > HIGH > MEDIUM > LOW
            query = query.order_by(
                db.case(
                    (DeliveryRequest.priority == RequestPriority.CRITICAL.value, 1),
                    (DeliveryRequest.priority == RequestPriority.HIGH.value, 2),
                    (DeliveryRequest.priority == RequestPriority.MEDIUM.value, 3),
                    (DeliveryRequest.priority == RequestPriority.LOW.value, 4),
                    else_=5,
                ),
                DeliveryRequest.created_at.desc(),
            )
        elif sort_by == "payload_desc":
            query = query.order_by(DeliveryRequest.payload_weight_kg.desc())
        else:
            query = query.order_by(DeliveryRequest.created_at.desc())

        requests_list = query.all()
        results = []

        for req in requests_list:
            # Most recent assignment
            latest_assignment = (
                DroneAssignment.query
                .filter_by(delivery_request_id=req.id)
                .order_by(DroneAssignment.id.desc())
                .first()
            )

            # Selected or best feasible route (prefer assignment's exact route)
            selected_route = cls._select_best_route_for_request(req.id, assignment=latest_assignment)
            waypoints_list, path_distance_km = cls._compute_route_waypoints_and_distance(selected_route)
            has_valid_route = len(waypoints_list) >= 2 and path_distance_km > 0.001

            # Active simulation run
            active_sim = None
            if latest_assignment:
                active_sim = (
                    SimulationRun.query
                    .filter_by(assignment_id=latest_assignment.id)
                    .order_by(SimulationRun.id.desc())
                    .first()
                )

            effective_dist = path_distance_km if path_distance_km > 0 else (
                float(selected_route.estimated_distance_km) if selected_route else None
            )

            from app.services.delivery_management_service import classify_operational_status, get_status_meta

            asgn_status = latest_assignment.status if latest_assignment else "UNASSIGNED"
            has_active_asgn = bool(latest_assignment and latest_assignment.status == AssignmentStatus.ACTIVE.value)
            op_status = classify_operational_status(
                db_status=req.status,
                assignment_status=asgn_status if latest_assignment else None,
                has_active_assignment=has_active_asgn,
                has_valid_route=has_valid_route,
            )
            op_meta = get_status_meta(op_status)

            plat_f = float(req.pickup_latitude)
            plon_f = float(req.pickup_longitude)
            dlat_f = float(req.destination_latitude)
            dlon_f = float(req.destination_longitude)
            p_label = (
                getattr(req, "pickup_contact_name", None)
                or cls._known_landmark_name(plat_f, plon_f)
                or f"{plat_f:.4f}, {plon_f:.4f}"
            )
            d_label = (
                getattr(req, "delivery_contact_name", None)
                or cls._known_landmark_name(dlat_f, dlon_f)
                or f"{dlat_f:.4f}, {dlon_f:.4f}"
            )

            record = {
                "id": req.id,
                "request_reference": req.request_reference or f"REQ-{req.id}",
                "requester_id": req.requester_id,
                "requester_name": req.requester.full_name if req.requester else "Unknown",
                "emergency_type": req.emergency_type,
                "priority": req.priority,
                "status": req.status,
                "operational_status": op_status,
                "operational_label": op_meta["label"],
                "operational_tone": op_meta["tone"],
                "pickup_label": p_label,
                "destination_label": d_label,
                "assigned_operator": "Assigned Dispatch Operator" if latest_assignment else "Unassigned",
                "payload_weight_kg": float(req.payload_weight_kg),
                "created_at": req.created_at.strftime("%Y-%m-%d %H:%M UTC") if req.created_at else "-",
                "created_date_iso": req.created_at.strftime("%Y-%m-%d") if req.created_at else "",
                "description": req.description or "No description provided",
                "assignment_id": latest_assignment.id if latest_assignment else None,
                "assignment_status": asgn_status,
                "drone_code": latest_assignment.drone.drone_code if latest_assignment and latest_assignment.drone else None,
                "drone_model": latest_assignment.drone.model_name if latest_assignment and latest_assignment.drone else None,
                "cruise_speed_kmh": float(latest_assignment.drone.cruise_speed_kmh) if latest_assignment and latest_assignment.drone else None,
                "estimated_distance_km": round(effective_dist, 3) if effective_dist is not None else None,
                "estimated_duration_min": float(selected_route.estimated_duration_minutes) if selected_route else None,
                "estimated_energy_wh": float(selected_route.estimated_energy_wh) if selected_route else None,
                "waypoint_count": len(waypoints_list),
                "has_valid_route": has_valid_route,
                "simulation_id": active_sim.id if active_sim else None,
                "simulation_status": active_sim.status if active_sim else None,
                "progress_percent": active_sim.current_progress_percent if active_sim else 0.0,
            }
            results.append(record)

        return results

    @classmethod
    def get_route_analytics_comparison(cls) -> Dict[str, Any]:
        """Compares baseline shortest-feasible corridors vs. weighted-objective optimizer.

        Uses Pandas DataFrames to compute statistical aggregations, energy variances,
        and feasibility distributions across identical delivery scenarios.
        """
        routes = Route.query.all()
        if not routes:
            return cls._empty_route_analytics()

        # Build Pandas DataFrame from persisted Route entities
        data = []
        for r in routes:
            algo_raw = r.algorithm_name
            # Parse algorithm type: baseline vs multi-objective
            if "DIRECT" in algo_raw.upper() or "BASELINE" in algo_raw.upper():
                method_group = "BASELINE_SHORTEST"
            else:
                method_group = "WEIGHTED_OPTIMIZER"

            data.append({
                "route_id": r.id,
                "delivery_request_id": r.delivery_request_id,
                "algorithm_name": r.algorithm_name,
                "method_group": method_group,
                "distance_km": float(r.estimated_distance_km),
                "duration_minutes": float(r.estimated_duration_minutes),
                "energy_wh": float(r.estimated_energy_wh),
                "route_score": float(r.route_score) if r.route_score is not None else None,
                "feasibility_status": r.feasibility_status,
                "is_feasible": 1 if r.feasibility_status == FeasibilityStatus.FEASIBLE.value else 0,
                "rejection_reason": r.rejection_reason or "None",
            })

        df = pd.DataFrame(data)

        # Group comparisons: Baseline Shortest vs. Weighted Optimizer
        baseline_df = df[df["method_group"] == "BASELINE_SHORTEST"]
        optimizer_df = df[df["method_group"] == "WEIGHTED_OPTIMIZER"]

        baseline_feasible = baseline_df[baseline_df["is_feasible"] == 1]
        optimizer_feasible = optimizer_df[optimizer_df["is_feasible"] == 1]

        def get_stats(subset: pd.DataFrame) -> Dict[str, float]:
            if subset.empty:
                return {
                    "avg_distance_km": 0.0,
                    "avg_duration_min": 0.0,
                    "avg_energy_wh": 0.0,
                    "min_energy_wh": 0.0,
                    "max_energy_wh": 0.0,
                    "total_routes": 0,
                    "feasible_count": 0,
                    "feasibility_rate_pct": 0.0,
                }
            return {
                "avg_distance_km": round(float(subset["distance_km"].mean()), 2),
                "avg_duration_min": round(float(subset["duration_minutes"].mean()), 2),
                "avg_energy_wh": round(float(subset["energy_wh"].mean()), 2),
                "min_energy_wh": round(float(subset["energy_wh"].min()), 2),
                "max_energy_wh": round(float(subset["energy_wh"].max()), 2),
                "total_routes": int(len(subset)),
                "feasible_count": int(subset["is_feasible"].sum()),
                "feasibility_rate_pct": round(float(subset["is_feasible"].mean() * 100.0), 1),
            }

        baseline_stats = get_stats(baseline_df)
        optimizer_stats = get_stats(optimizer_df)

        # Rejection reasons breakdown using Pandas value_counts
        infeasible_df = df[df["is_feasible"] == 0]
        reasons_dist = {}
        if not infeasible_df.empty:
            for raw_reason in infeasible_df["rejection_reason"]:
                # Split multiple semicolon-separated reasons
                for sub_reason in str(raw_reason).split(";"):
                    cleaned = sub_reason.strip()
                    if cleaned and cleaned != "None":
                        # Categorize category label
                        if "payload" in cleaned.lower():
                            cat = "Payload Limit Exceeded"
                        elif "battery" in cleaned.lower() or "reserve" in cleaned.lower():
                            cat = "Battery Reserve Margin Breached"
                        elif "wind" in cleaned.lower():
                            cat = "Wind Speed Limit Exceeded"
                        elif "visibility" in cleaned.lower():
                            cat = "Low Visibility Hazard"
                        elif "precipitation" in cleaned.lower():
                            cat = "Excessive Precipitation Hazard"
                        elif "weather" in cleaned.lower():
                            cat = "Missing Weather Observation Data"
                        else:
                            cat = cleaned[:40]
                        reasons_dist[cat] = reasons_dist.get(cat, 0) + 1

        # Delivery status distribution
        req_df = pd.DataFrame([
            {"status": r.status} for r in DeliveryRequest.query.all()
        ])
        status_dist = {}
        if not req_df.empty:
            status_dist = req_df["status"].value_counts().to_dict()

        # Drone utilization distribution
        drone_df = pd.DataFrame([
            {"status": d.status} for d in Drone.query.filter_by(is_decommissioned=False).all()
        ])
        drone_dist = {}
        if not drone_df.empty:
            drone_dist = drone_df["status"].value_counts().to_dict()

        # AnalysisLog predicted vs actual simulated outcomes comparison
        logs = AnalysisLog.query.all()
        audit_records = []
        for l in logs:
            pred = l.get_predicted_metrics()
            act = l.get_actual_metrics()
            audit_records.append({
                "algorithm": l.algorithm_name,
                "scenario": l.scenario_reference,
                "pred_distance_km": float(pred.get("distance_km", 0.0)),
                "actual_distance_km": float(act.get("distance_km", 0.0)),
                "pred_energy_wh": float(pred.get("energy_wh", 0.0)),
                "actual_energy_wh": float(act.get("energy_wh", 0.0)),
                "pred_duration_min": float(pred.get("duration_min", 0.0)),
                "actual_duration_min": float(act.get("duration_min", 0.0)),
                "evaluation_status": l.evaluation_status,
            })

        audit_df = pd.DataFrame(audit_records)
        accuracy_metrics = {
            "total_audited_missions": len(audit_df),
            "energy_mean_error_wh": 0.0,
            "duration_mean_error_min": 0.0,
        }
        if not audit_df.empty and len(audit_df) > 0:
            if "actual_energy_wh" in audit_df and "pred_energy_wh" in audit_df:
                audit_df["energy_error"] = (audit_df["actual_energy_wh"] - audit_df["pred_energy_wh"]).abs()
                accuracy_metrics["energy_mean_error_wh"] = round(float(audit_df["energy_error"].mean()), 2)
            if "actual_duration_min" in audit_df and "pred_duration_min" in audit_df:
                audit_df["duration_error"] = (audit_df["actual_duration_min"] - audit_df["pred_duration_min"]).abs()
                accuracy_metrics["duration_mean_error_min"] = round(float(audit_df["duration_error"].mean()), 2)

        return {
            "baseline": baseline_stats,
            "optimizer": optimizer_stats,
            "reasons_distribution": reasons_dist,
            "status_distribution": status_dist,
            "drone_distribution": drone_dist,
            "accuracy_metrics": accuracy_metrics,
            "total_scenarios_evaluated": int(df["delivery_request_id"].nunique()),
        }

    @classmethod
    def _empty_route_analytics(cls) -> Dict[str, Any]:
        """Provides a safe empty-state structure when no routes are in the database."""
        empty_stats = {
            "avg_distance_km": 0.0,
            "avg_duration_min": 0.0,
            "avg_energy_wh": 0.0,
            "min_energy_wh": 0.0,
            "max_energy_wh": 0.0,
            "total_routes": 0,
            "feasible_count": 0,
            "feasibility_rate_pct": 0.0,
        }
        return {
            "baseline": empty_stats,
            "optimizer": empty_stats,
            "reasons_distribution": {},
            "status_distribution": {},
            "drone_distribution": {},
            "accuracy_metrics": {
                "total_audited_missions": 0,
                "energy_mean_error_wh": 0.0,
                "duration_mean_error_min": 0.0,
            },
            "total_scenarios_evaluated": 0,
        }

    @classmethod
    def export_deliveries_csv(cls, user: User, filters: Optional[Dict[str, Any]] = None) -> str:
        """Generates a sanitized CSV export string for authorized users.

        Sanitizes cell contents against spreadsheet formula injection (=, +, -, @).
        """
        if filters is None:
            filters = {}

        records = cls.get_delivery_monitoring_data(
            user=user,
            status_filter=filters.get("status"),
            priority_filter=filters.get("priority"),
            emergency_type_filter=filters.get("emergency_type"),
            search_query=filters.get("search"),
            sort_by=filters.get("sort_by", "created_desc"),
        )

        output = io.StringIO()
        fieldnames = [
            "Request ID",
            "Requester",
            "Emergency Type",
            "Priority",
            "Lifecycle Status",
            "Payload (kg)",
            "Creation Timestamp",
            "Assigned Drone Code",
            "Drone Hardware Model",
            "Assignment Status",
            "Est. Distance (km)",
            "Est. Duration (min)",
            "Est. Energy (Wh)",
            "Simulation Status",
            "Sim. Progress (%)",
        ]

        writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()

        def sanitize(val: Any) -> str:
            s = str(val or "")
            if s.startswith(("=", "+", "-", "@")):
                return "'" + s
            return s

        for r in records:
            writer.writerow({
                "Request ID": sanitize(f"#{r['id']}"),
                "Requester": sanitize(r["requester_name"]),
                "Emergency Type": sanitize(r["emergency_type"]),
                "Priority": sanitize(r["priority"]),
                "Lifecycle Status": sanitize(r["status"]),
                "Payload (kg)": f"{r['payload_weight_kg']:.2f}",
                "Creation Timestamp": sanitize(r["created_at"]),
                "Assigned Drone Code": sanitize(r["drone_code"] or "UNASSIGNED"),
                "Drone Hardware Model": sanitize(r["drone_model"] or "N/A"),
                "Assignment Status": sanitize(r["assignment_status"]),
                "Est. Distance (km)": f"{r['estimated_distance_km']:.2f}" if r["estimated_distance_km"] is not None else "-",
                "Est. Duration (min)": f"{r['estimated_duration_min']:.1f}" if r["estimated_duration_min"] is not None else "-",
                "Est. Energy (Wh)": f"{r['estimated_energy_wh']:.1f}" if r["estimated_energy_wh"] is not None else "-",
                "Simulation Status": sanitize(r["simulation_status"] or "NOT_STARTED"),
                "Sim. Progress (%)": f"{r['progress_percent']:.1f}%",
            })

        return output.getvalue()

    @classmethod
    def get_smart_booking_and_financial_analytics(cls) -> Dict[str, Any]:
        """Calculates comprehensive financial, weather resilience, and booking metrics (Module 13).
        
        Explicitly distinguishes between estimated potential quote revenue vs.
        actual completed cashless simulated transactions in the ledger.
        """
        from app.models.drone_booking import DroneBooking, BookingStatus
        from app.models.payment_transaction import PaymentTransaction, PaymentStatus, RefundTransaction
        from app.models.drone_quote import DroneQuote

        bookings = DroneBooking.query.all()
        quotes = DroneQuote.query.all()
        payments = PaymentTransaction.query.all()
        refunds = RefundTransaction.query.all()

        total_bookings_count = len(bookings)
        completed_bookings = [b for b in bookings if b.status == BookingStatus.DELIVERED.value]
        weather_cancellations = [b for b in bookings if b.status == BookingStatus.WEATHER_BLOCKED.value]
        weather_reroutes = [b for b in bookings if b.status in (BookingStatus.REROUTED.value, BookingStatus.DIVERTED.value)]

        # 1. Booking count by day
        booking_days: Dict[str, int] = {}
        for b in bookings:
            if b.created_at:
                day_str = b.created_at.strftime("%Y-%m-%d")
                booking_days[day_str] = booking_days.get(day_str, 0) + 1
        bookings_by_day = [{"date": k, "count": v} for k, v in sorted(booking_days.items())]

        # 2. Drone Utilization
        active_drones = Drone.query.filter_by(is_decommissioned=False).all()
        total_drones_count = len(active_drones)
        in_transit_count = sum(1 for d in active_drones if d.status == DroneStatus.IN_TRANSIT.value)
        drone_utilization_pct = round((in_transit_count / total_drones_count * 100.0), 1) if total_drones_count > 0 else 0.0

        # 3. Successful delivery percentage
        closed_bookings = [b for b in bookings if b.status in (BookingStatus.DELIVERED.value, BookingStatus.CANCELLED.value, BookingStatus.WEATHER_BLOCKED.value, BookingStatus.DIVERTED.value)]
        success_delivery_pct = round((len(completed_bookings) / len(closed_bookings) * 100.0), 1) if closed_bookings else 100.0

        # 4 & 5. Weather stats
        weather_cancel_count = len(weather_cancellations)
        weather_reroute_count = len(weather_reroutes)

        # 6. Actual Revenue vs Estimated Potential Revenue by Month
        paid_txns = [p for p in payments if p.payment_status == PaymentStatus.PAID.value]
        revenue_monthly: Dict[str, Decimal] = {}
        for p in paid_txns:
            if p.paid_at:
                m_str = p.paid_at.strftime("%Y-%m")
                revenue_monthly[m_str] = revenue_monthly.get(m_str, Decimal("0.00")) + p.final_amount
            elif p.created_at:
                m_str = p.created_at.strftime("%Y-%m")
                revenue_monthly[m_str] = revenue_monthly.get(m_str, Decimal("0.00")) + p.final_amount

        # Estimated revenue from all quotes generated
        estimated_monthly: Dict[str, Decimal] = {}
        for q in quotes:
            if q.created_at:
                m_str = q.created_at.strftime("%Y-%m")
                estimated_monthly[m_str] = estimated_monthly.get(m_str, Decimal("0.00")) + q.total_price

        all_months = sorted(set(list(revenue_monthly.keys()) + list(estimated_monthly.keys())))
        revenue_by_month = [
            {
                "month": m,
                "actual_revenue": float(revenue_monthly.get(m, Decimal("0.00"))),
                "estimated_revenue": float(estimated_monthly.get(m, Decimal("0.00"))),
            }
            for m in all_months
        ]

        # 7. Refund amount by month
        refund_monthly: Dict[str, Decimal] = {}
        for r in refunds:
            if r.created_at:
                m_str = r.created_at.strftime("%Y-%m")
                refund_monthly[m_str] = refund_monthly.get(m_str, Decimal("0.00")) + r.amount
        refund_by_month = [
            {"month": m, "refund_amount": float(v)} for m, v in sorted(refund_monthly.items())
        ]

        # 8. Payment Success vs Failure ratio
        paid_count = len(paid_txns)
        failed_count = sum(1 for p in payments if p.payment_status == PaymentStatus.FAILED.value)
        pending_count = sum(1 for p in payments if p.payment_status == PaymentStatus.PENDING.value)
        total_attempts = paid_count + failed_count
        payment_success_rate = round((paid_count / total_attempts * 100.0), 1) if total_attempts > 0 else 100.0

        # 9. Average delivery price
        total_actual_revenue = sum((float(p.final_amount) for p in paid_txns), 0.0)
        avg_delivery_price = round(total_actual_revenue / paid_count, 2) if paid_count > 0 else 0.0

        # 10. Average delivery duration (minutes)
        durations = [float(q.estimated_delivery_duration_min) for q in quotes if q.estimated_delivery_duration_min]
        avg_delivery_duration_min = round(sum(durations) / len(durations), 1) if durations else 0.0

        return {
            "total_bookings_count": total_bookings_count,
            "bookings_by_day": bookings_by_day,
            "drone_utilization_pct": drone_utilization_pct,
            "successful_delivery_pct": success_delivery_pct,
            "weather_cancellations_count": weather_cancel_count,
            "weather_reroutes_count": weather_reroute_count,
            "revenue_by_month": revenue_by_month,
            "refund_by_month": refund_by_month,
            "payment_metrics": {
                "paid_count": paid_count,
                "failed_count": failed_count,
                "pending_count": pending_count,
                "success_rate_pct": payment_success_rate,
            },
            "financial_summary": {
                "total_actual_revenue": round(total_actual_revenue, 2),
                "total_refunds": round(sum((float(r.amount) for r in refunds), 0.0), 2),
                "average_delivery_price": avg_delivery_price,
            },
            "average_delivery_duration_min": avg_delivery_duration_min,
        }
