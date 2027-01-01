"""Intelligent Drone Safety, Emergency Prevention, Decision Engine & Recovery Integration.

Reuses existing DroneDispatch tables (zero new tables, zero migrations):
- SafeDiversionLocation: verified persisted emergency landing sites (never invents sites)
- WeatherIntelligenceService / WeatherSnapshot: atmospheric risk checks
- RequestActivity: immutable emergency incident & resolution audit trail
- NotificationService: deduplicated role-scoped operator/requester alerts
- DeliveryRecoveryService: replacement drone feasibility & reassignment

All hardware telemetry & scenario injections are explicitly labelled SIMULATED.
Never claims physical drone control or marks emergency-landed deliveries as DELIVERED.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from flask import current_app, has_app_context

from app.extensions import db
from app.models.delivery_request import DeliveryRequest, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.drone_assignment import AssignmentStatus, DroneAssignment
from app.models.request_activity import RequestActivity
from app.models.route import FeasibilityStatus, Route
from app.models.route_waypoint import RouteWaypoint
from app.models.user import User, UserRole
from app.models.weather_intelligence import SafeDiversionLocation, WeatherAlert, WeatherClassification
from app.models.weather_snapshot import WeatherSnapshot
from app.services.delivery_management_service import (
    _find_available_drones,
    _get_active_assignment,
    _get_valid_feasible_route,
    _pick_best_drone_for_request,
    _validate_coordinates,
)
from app.services.notification_service import NotificationService
from app.services.route_optimizer import estimate_energy_consumption, estimate_travel_time, haversine_distance
from app.services.weather_intelligence_service import WeatherIntelligenceService

EMERGENCY_TYPES: Dict[str, Dict[str, str]] = {
    "BATTERY_CRITICAL": {"label": "Critical Battery", "default_severity": "CRITICAL", "category": "BATTERY"},
    "WEATHER_UNSAFE": {"label": "Unsafe Weather", "default_severity": "HIGH", "category": "WEATHER"},
    "PAYLOAD_OVERLOAD": {"label": "Payload Overload", "default_severity": "HIGH", "category": "PAYLOAD"},
    "MOTOR_FAILURE": {"label": "Motor Failure", "default_severity": "CRITICAL", "category": "HARDWARE"},
    "PROPELLER_DAMAGE": {"label": "Propeller Damage", "default_severity": "CRITICAL", "category": "HARDWARE"},
    "GPS_SIGNAL_LOST": {"label": "GPS Signal Lost", "default_severity": "HIGH", "category": "NAVIGATION"},
    "COMMUNICATION_LOST": {"label": "Communication Lost", "default_severity": "CRITICAL", "category": "COMMUNICATION"},
    "EXCESSIVE_VIBRATION": {"label": "Excessive Vibration", "default_severity": "HIGH", "category": "HARDWARE"},
    "TEMPERATURE_CRITICAL": {"label": "Critical Temperature", "default_severity": "CRITICAL", "category": "HARDWARE"},
    "ROUTE_BLOCKED": {"label": "Route Blocked", "default_severity": "HIGH", "category": "ROUTE"},
    "UNEXPECTED_FLIGHT_DEVIATION": {"label": "Unexpected Flight Deviation", "default_severity": "MEDIUM", "category": "NAVIGATION"},
}

DEV_TEST_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "sudden_battery_drop": {
        "label": "Sudden Battery Drop",
        "emergency_type": "BATTERY_CRITICAL",
        "description": "Drops simulated remaining battery to 11% to verify reserve cutoff & landing evaluation.",
        "overrides": {"battery_pct": 11.0},
    },
    "strong_wind": {
        "label": "Strong Wind (16.5 m/s)",
        "emergency_type": "WEATHER_UNSAFE",
        "description": "Injects high crosswind exceeding safe cutoff (12 m/s) along route corridor.",
        "overrides": {"wind_speed_mps": 16.5, "wind_gust_mps": 22.0},
    },
    "heavy_rainfall": {
        "label": "Heavy Rainfall (14 mm/h)",
        "emergency_type": "WEATHER_UNSAFE",
        "description": "Injects intense rainfall & reduced visibility (2.1 km) requiring reassessment.",
        "overrides": {"precipitation_mmh": 14.0, "visibility_km": 2.1},
    },
    "excessive_payload": {
        "label": "Excessive Payload",
        "emergency_type": "PAYLOAD_OVERLOAD",
        "description": "Simulates cargo mass exceeding rated drone lift capacity (+2.5 kg above max rating).",
        "overrides": {"payload_overload_above_max_kg": 2.5},
    },
    "motor_failure": {
        "label": "Motor Failure (Rotor #2)",
        "emergency_type": "MOTOR_FAILURE",
        "description": "Simulates loss of thrust on Motor #2 requiring emergency landing or escalation.",
        "overrides": {"motor_health_pct": 18.0, "flight_stability_pct": 25.0},
    },
    "gps_loss": {
        "label": "GPS Signal Loss",
        "emergency_type": "GPS_SIGNAL_LOST",
        "description": "Simulates satellite navigation drop to 12% link quality.",
        "overrides": {"navigation_signal_pct": 12.0},
    },
    "communication_failure": {
        "label": "Communication Failure",
        "emergency_type": "COMMUNICATION_LOST",
        "description": "Simulates telemetry & command uplink loss (8% signal).",
        "overrides": {"communication_signal_pct": 8.0},
    },
    "route_blockage": {
        "label": "Route Blockage",
        "emergency_type": "ROUTE_BLOCKED",
        "description": "Simulates temporary airspace restriction across planned corridor and generates an alternate detour.",
        "overrides": {"route_blocked": True},
    },
    "excessive_vibration": {
        "label": "Excessive Vibration",
        "emergency_type": "EXCESSIVE_VIBRATION",
        "description": "Simulates abnormal 3.4g frame oscillation and degraded propeller balance (42%).",
        "overrides": {"vibration_g": 3.4, "propeller_condition_pct": 42.0, "flight_stability_pct": 48.0},
    },
}

# In-memory simulated fault state (never touches real hardware or persistent DB drone rows)
_ACTIVE_SIM_SCENARIOS: Dict[str, Dict[str, Any]] = {}

MANDATORY_RESERVE_PCT = 15.0
LOW_BATTERY_WARN_PCT = 30.0
CRITICAL_BATTERY_PCT = 18.0
INCIDENT_DEDUP_WINDOW_MINUTES = 10


def _is_production() -> bool:
    if os.getenv("VERCEL") == "1":
        return True
    if has_app_context() and str(current_app.config.get("ENV", "")).lower() == "production":
        return True
    return os.getenv("FLASK_ENV", "").lower() == "production"


class EmergencySafetyService:
    """Centralized safety validation, predictive risk monitoring & emergency decision engine."""

    # ------------------------------------------------------------------
    # Development-only simulation scenarios (strictly isolated in memory)
    # ------------------------------------------------------------------
    @classmethod
    def get_active_scenarios(cls) -> Dict[str, Dict[str, Any]]:
        return dict(_ACTIVE_SIM_SCENARIOS)

    @classmethod
    def set_sim_scenario(
        cls,
        scenario_key: str,
        delivery_request_id: Optional[int] = None,
        exclusive: bool = True,
    ) -> Dict[str, Any]:
        """Activate a simulated stress scenario in memory.

        By default (exclusive=True), clears all previously active scenarios so each
        scenario runs independently with zero fault contamination.
        """
        if _is_production():
            raise PermissionError("Emergency simulation test scenarios are strictly disabled in production.")
        meta = DEV_TEST_SCENARIOS.get(scenario_key)
        if not meta:
            raise ValueError(f"Unknown scenario '{scenario_key}'.")
        if exclusive:
            _ACTIVE_SIM_SCENARIOS.clear()
        entry = {
            "key": scenario_key,
            "label": meta["label"],
            "emergency_type": meta["emergency_type"],
            "description": meta["description"],
            "overrides": dict(meta["overrides"]),
            "delivery_request_id": delivery_request_id,
            "source": "SIMULATED",
            "activated_at": datetime.now(timezone.utc).isoformat(),
        }
        _ACTIVE_SIM_SCENARIOS[scenario_key] = entry
        return entry

    @classmethod
    def _effective_payload_kg(
        cls,
        request_obj: DeliveryRequest,
        drone: Optional[Drone],
        overrides: Dict[str, Any],
    ) -> float:
        base_kg = float(request_obj.payload_weight_kg or 0.0)
        if overrides.get("payload_overload_above_max_kg") is not None:
            max_kg = float(drone.maximum_payload_kg) if drone else max(base_kg, 5.0)
            return round(max(base_kg, max_kg) + float(overrides["payload_overload_above_max_kg"]), 2)
        if overrides.get("payload_overload_delta_kg") is not None:
            return round(base_kg + float(overrides["payload_overload_delta_kg"]), 2)
        return round(base_kg, 2)

    @classmethod
    def _generate_detour_route(
        cls,
        pickup: Tuple[float, float],
        dest: Tuple[float, float],
        blocked_point: Tuple[float, float],
    ) -> List[List[float]]:
        """Generate a clearly labeled SIMULATED lateral detour polyline bypassing a blocked corridor midpoint."""
        dlat = dest[0] - pickup[0]
        dlon = dest[1] - pickup[1]
        norm = (dlat ** 2 + dlon ** 2) ** 0.5 or 1.0
        # Perpendicular unit vector offset (~1.4 km lateral detour)
        perp_lat = (-dlon / norm) * 0.013
        perp_lon = (dlat / norm) * 0.013
        w1 = [round(pickup[0] + dlat * 0.25 + perp_lat * 0.75, 6), round(pickup[1] + dlon * 0.25 + perp_lon * 0.75, 6)]
        w2 = [round(blocked_point[0] + perp_lat * 1.15, 6), round(blocked_point[1] + perp_lon * 1.15, 6)]
        w3 = [round(pickup[0] + dlat * 0.75 + perp_lat * 0.75, 6), round(pickup[1] + dlon * 0.75 + perp_lon * 0.75, 6)]
        return [[round(pickup[0], 6), round(pickup[1], 6)], w1, w2, w3, [round(dest[0], 6), round(dest[1], 6)]]

    @classmethod
    def reset_sim_scenario(cls, scenario_key: Optional[str] = None) -> None:
        if scenario_key:
            _ACTIVE_SIM_SCENARIOS.pop(scenario_key, None)
        else:
            _ACTIVE_SIM_SCENARIOS.clear()

    @classmethod
    def _merged_overrides(cls) -> Dict[str, Any]:
        merged: Dict[str, Any] = {}
        for item in _ACTIVE_SIM_SCENARIOS.values():
            merged.update(item.get("overrides") or {})
        return merged

    # ------------------------------------------------------------------
    # 1. Predictive Battery Intelligence
    # ------------------------------------------------------------------
    @classmethod
    def predict_battery_mission(
        cls,
        current_battery_wh: float,
        battery_capacity_wh: float,
        cargo_weight_kg: float,
        route_distance_km: float,
        cruise_speed_kmh: float = 60.0,
        wind_speed_mps: float = 3.0,
        return_distance_km: Optional[float] = None,
        actual_simulated_consumed_wh: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Predict mission energy consumption, reserve adequacy & safe-return feasibility."""
        cap = max(1.0, float(battery_capacity_wh or 1000.0))
        curr = max(0.0, min(cap, float(current_battery_wh or 0.0)))
        speed = max(10.0, float(cruise_speed_kmh or 60.0))
        dist = max(0.0, float(route_distance_km or 0.0))
        ret_dist = dist if return_distance_km is None else max(0.0, float(return_distance_km))

        init_pct = round((curr / cap) * 100.0, 1)
        outbound_min = estimate_travel_time(dist, speed, max(0.0, float(wind_speed_mps or 0.0)))
        return_min = estimate_travel_time(ret_dist, speed, max(0.0, float(wind_speed_mps or 0.0)))

        outbound_wh = estimate_energy_consumption(dist, outbound_min, float(cargo_weight_kg or 0.0), speed, include_return_trip=False)
        return_wh = estimate_energy_consumption(ret_dist, return_min, 0.0, speed, include_return_trip=False)
        reserve_wh = cap * (MANDATORY_RESERVE_PCT / 100.0)
        total_required_wh = outbound_wh + return_wh + reserve_wh

        predicted_rem_wh = curr - (outbound_wh + return_wh)
        predicted_rem_pct = round((predicted_rem_wh / cap) * 100.0, 1)
        can_safely_return = curr >= total_required_wh

        if curr < outbound_wh + reserve_wh:
            status = "INSUFFICIENT ENERGY"
        elif init_pct <= CRITICAL_BATTERY_PCT or predicted_rem_pct < MANDATORY_RESERVE_PCT:
            status = "CRITICAL BATTERY"
        elif init_pct <= LOW_BATTERY_WARN_PCT or predicted_rem_pct < 25.0:
            status = "LOW BATTERY WARNING"
        else:
            status = "NORMAL"

        result = {
            "initial_battery_pct": init_pct,
            "available_wh": round(curr, 2),
            "capacity_wh": round(cap, 2),
            "route_distance_km": round(dist, 3),
            "return_distance_km": round(ret_dist, 3),
            "estimated_flight_duration_min": round(outbound_min, 2),
            "estimated_return_duration_min": round(return_min, 2),
            "outbound_energy_wh": round(outbound_wh, 2),
            "return_or_diversion_energy_wh": round(return_wh, 2),
            "mandatory_reserve_pct": MANDATORY_RESERVE_PCT,
            "mandatory_reserve_wh": round(reserve_wh, 2),
            "total_required_wh": round(total_required_wh, 2),
            "predicted_remaining_wh": round(max(0.0, predicted_rem_wh), 2),
            "predicted_remaining_pct": predicted_rem_pct,
            "can_safely_return": can_safely_return,
            "status": status,
            "source": "SIMULATED",
        }
        if actual_simulated_consumed_wh is not None:
            actual = max(0.0, float(actual_simulated_consumed_wh))
            result["actual_simulated_consumed_wh"] = round(actual, 2)
            result["variance_wh"] = round(actual - outbound_wh, 2)
        return result

    # ------------------------------------------------------------------
    # 2. Live Weather Risk Monitoring
    # ------------------------------------------------------------------
    @classmethod
    def classify_weather_risk(
        cls,
        wind_speed_mps: float,
        wind_gust_mps: float = 0.0,
        precipitation_mmh: float = 0.0,
        visibility_km: float = 10.0,
    ) -> str:
        """Four-tier weather risk classification: SAFE, CAUTION, HIGH RISK, UNSAFE."""
        eff_wind = max(float(wind_speed_mps or 0.0), float(wind_gust_mps or 0.0) * 0.85)
        rain = float(precipitation_mmh or 0.0)
        vis = float(visibility_km if visibility_km is not None else 10.0)

        if eff_wind > 12.0 or rain > 8.0 or vis < 3.0:
            return "UNSAFE"
        if eff_wind > 9.5 or rain > 5.0 or vis < 4.5:
            return "HIGH RISK"
        if eff_wind > 7.5 or rain > 2.0 or vis < 6.0:
            return "CAUTION"
        return "SAFE"

    @classmethod
    def assess_weather_risk(
        cls,
        waypoints: Sequence[Tuple[float, float]],
        request_id: Optional[int] = None,
        extra_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate weather risk along route coordinates and distinguish observed vs simulated data."""
        overrides = cls._merged_overrides()
        if extra_overrides:
            overrides.update(extra_overrides)

        # Check for stored WeatherSnapshot linked to this request
        snapshot = None
        if request_id:
            snapshot = (
                WeatherSnapshot.query.filter_by(delivery_request_id=request_id)
                .order_by(WeatherSnapshot.captured_at.desc())
                .first()
            )

        if overrides.get("wind_speed_mps") is not None or overrides.get("precipitation_mmh") is not None:
            wind = float(overrides.get("wind_speed_mps", 4.0))
            gust = float(overrides.get("wind_gust_mps", wind * 1.25))
            rain = float(overrides.get("precipitation_mmh", 0.0))
            vis = float(overrides.get("visibility_km", 10.0))
            source = "SIMULATED_SCENARIO"
            summary = "Active simulated weather stress scenario"
        elif snapshot:
            wind = float(snapshot.wind_speed or 3.0)
            gust = round(wind * 1.2, 2)
            rain = float(snapshot.precipitation or 0.0)
            vis = float(snapshot.visibility or 10.0)
            is_live_snap = str(snapshot.simulated_or_live or "").upper() == "LIVE"
            source = "OBSERVED_SNAPSHOT" if is_live_snap else "SIMULATED"
            summary = snapshot.weather_summary or f"Saved snapshot ({snapshot.source or 'WeatherService'})"
        else:
            if waypoints:
                lat0, lon0 = waypoints[0]
                obs = WeatherIntelligenceService.sample_weather_at_coordinate(lat0, lon0)
                wind = float(obs.wind_speed_mps)
                gust = round(wind * 1.18, 2)
                rain = float(obs.precipitation_mmh)
                vis = float(obs.visibility_km)
                source = "SIMULATED"
                summary = obs.weather_summary
            else:
                wind, gust, rain, vis = 3.2, 4.1, 0.0, 10.0
                source = "SIMULATED"
                summary = "Baseline simulated clear conditions"

        risk_level = cls.classify_weather_risk(wind, gust, rain, vis)
        return {
            "risk_level": risk_level,
            "wind_speed_mps": round(wind, 2),
            "wind_gust_mps": round(gust, 2),
            "precipitation_mmh": round(rain, 2),
            "visibility_km": round(vis, 2),
            "summary": summary,
            "source": source,
            "is_simulated": source != "OBSERVED_SNAPSHOT",
            "safe_to_fly": risk_level in ("SAFE", "CAUTION"),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------
    # 3. Simulated Drone Health Monitoring
    # ------------------------------------------------------------------
    @classmethod
    def evaluate_drone_health(
        cls,
        drone: Optional[Drone],
        extra_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate clearly labelled SIMULATED onboard health telemetry."""
        overrides = cls._merged_overrides()
        if extra_overrides:
            overrides.update(extra_overrides)

        maint = bool(drone and drone.status == DroneStatus.MAINTENANCE.value)
        decomm = bool(drone and drone.is_decommissioned)

        motor = float(overrides.get("motor_health_pct", 35.0 if maint else 96.0))
        prop = float(overrides.get("propeller_condition_pct", 55.0 if maint else 95.0))
        vib = float(overrides.get("vibration_g", 1.8 if maint else 0.42))
        temp = float(overrides.get("temperature_c", 38.0))
        gps = float(overrides.get("navigation_signal_pct", 97.0))
        comms = float(overrides.get("communication_signal_pct", 96.0))
        stability = float(overrides.get("flight_stability_pct", 45.0 if maint else 98.0))

        faults: List[str] = []
        if decomm:
            faults.append("DECOMMISSIONED")
        if maint:
            faults.append("IN_MAINTENANCE")
        if motor < 50.0:
            faults.append("MOTOR_FAILURE")
        if prop < 55.0:
            faults.append("PROPELLER_DAMAGE")
        if vib > 2.2:
            faults.append("EXCESSIVE_VIBRATION")
        if temp > 65.0:
            faults.append("TEMPERATURE_CRITICAL")
        if gps < 40.0:
            faults.append("GPS_SIGNAL_LOST")
        if comms < 35.0:
            faults.append("COMMUNICATION_LOST")
        if stability < 55.0:
            faults.append("UNSTABLE_ATTITUDE")

        status = "FAULT" if any(f in faults for f in ("DECOMMISSIONED", "MOTOR_FAILURE", "COMMUNICATION_LOST", "TEMPERATURE_CRITICAL")) else (
            "DEGRADED" if faults else "NOMINAL"
        )
        return {
            "drone_code": drone.drone_code if drone else "UNASSIGNED",
            "status": status,
            "is_airworthy": status == "NOMINAL",
            "motor_health_pct": round(motor, 1),
            "propeller_condition_pct": round(prop, 1),
            "vibration_g": round(vib, 2),
            "temperature_c": round(temp, 1),
            "navigation_signal_pct": round(gps, 1),
            "communication_signal_pct": round(comms, 1),
            "flight_stability_pct": round(stability, 1),
            "faults": faults,
            "source": "SIMULATED",
        }

    # ------------------------------------------------------------------
    # 4. Pre-Flight Safety Gate
    # ------------------------------------------------------------------
    @classmethod
    def evaluate_preflight_safety(
        cls,
        request_obj: DeliveryRequest,
        drone: Optional[Drone],
        route: Optional[Route] = None,
        extra_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Validate ALL mandatory pre-flight safety criteria before booking or dispatch."""
        overrides = cls._merged_overrides()
        if extra_overrides:
            overrides.update(extra_overrides)

        blocking: List[str] = []
        warnings: List[str] = []

        if not _validate_coordinates(request_obj):
            blocking.append("Invalid pickup or destination coordinates.")

        if not drone:
            blocking.append("No drone assigned or available.")
        elif drone.is_decommissioned:
            blocking.append(f"Drone {drone.drone_code} is decommissioned.")
        elif drone.status == DroneStatus.MAINTENANCE.value:
            blocking.append(f"Drone {drone.drone_code} is under maintenance.")

        eff_payload = cls._effective_payload_kg(request_obj, drone, overrides)
        base_payload = float(request_obj.payload_weight_kg or 0.0)
        max_payload = float(drone.maximum_payload_kg) if drone else None
        payload_overloaded = bool(drone and eff_payload > float(drone.maximum_payload_kg))
        if payload_overloaded:
            blocking.append(
                f"Payload overload: {eff_payload:.2f} kg exceeds {drone.drone_code} max capacity {float(drone.maximum_payload_kg):.2f} kg "
                f"(+{eff_payload - float(drone.maximum_payload_kg):.2f} kg over limit)."
            )

        if route is None:
            route = _get_valid_feasible_route(request_obj.id)
        dist_km = (
            float(route.estimated_distance_km)
            if route and route.estimated_distance_km
            else haversine_distance(
                float(request_obj.pickup_latitude), float(request_obj.pickup_longitude),
                float(request_obj.destination_latitude), float(request_obj.destination_longitude),
            )
        )
        if dist_km < 0.05:
            blocking.append("Route distance is invalid (< 50 m).")
        if overrides.get("route_blocked"):
            blocking.append("Route blocked due to simulated airspace restriction.")

        wps = [(float(request_obj.pickup_latitude), float(request_obj.pickup_longitude)),
               (float(request_obj.destination_latitude), float(request_obj.destination_longitude))]
        weather = cls.assess_weather_risk(wps, request_id=request_obj.id, extra_overrides=overrides)
        if weather["risk_level"] == "UNSAFE":
            if weather["precipitation_mmh"] > 8.0 or weather["visibility_km"] < 3.0:
                blocking.append(
                    f"Weather UNSAFE — Heavy rain/low visibility ({weather['precipitation_mmh']} mm/h rain, {weather['visibility_km']} km visibility)."
                )
            else:
                blocking.append(f"Weather UNSAFE ({weather['wind_speed_mps']} m/s wind, {weather['wind_gust_mps']} m/s gusts).")
        elif weather["risk_level"] in ("CAUTION", "HIGH RISK"):
            warnings.append(f"Weather {weather['risk_level']}: {weather['summary']}")

        curr_batt = float(drone.current_battery_wh) if drone else 0.0
        cap_batt = float(drone.battery_capacity_wh) if drone else 1000.0
        if "battery_pct" in overrides:
            curr_batt = cap_batt * (float(overrides["battery_pct"]) / 100.0)

        battery = cls.predict_battery_mission(
            current_battery_wh=curr_batt,
            battery_capacity_wh=cap_batt,
            cargo_weight_kg=eff_payload,
            route_distance_km=dist_km,
            cruise_speed_kmh=float(drone.cruise_speed_kmh) if drone else 60.0,
            wind_speed_mps=weather["wind_speed_mps"],
        )
        if battery["status"] in ("INSUFFICIENT ENERGY", "CRITICAL BATTERY"):
            blocking.append(f"Battery safety failure ({battery['status']}: {battery['initial_battery_pct']}% available, {battery['total_required_wh']} Wh required).")
        elif battery["status"] == "LOW BATTERY WARNING":
            warnings.append(f"Low battery warning ({battery['initial_battery_pct']}%).")

        health = cls.evaluate_drone_health(drone, extra_overrides=overrides)
        if not health["is_airworthy"]:
            blocking.append(f"Drone health check failed ({health['status']}: {', '.join(health['faults'])}).")

        sites = WeatherIntelligenceService.get_or_seed_diversion_locations()
        if not sites:
            warnings.append("No verified safe diversion locations registered in database.")

        return {
            "approved": len(blocking) == 0,
            "blocking_reasons": blocking,
            "warnings": warnings,
            "payload": {
                "base_kg": round(base_payload, 2),
                "effective_kg": round(eff_payload, 2),
                "max_capacity_kg": round(max_payload, 2) if max_payload is not None else None,
                "overloaded": payload_overloaded,
                "excess_kg": round(max(0.0, eff_payload - max_payload), 2) if max_payload is not None else 0.0,
            },
            "battery": battery,
            "weather": weather,
            "health": health,
            "route_blocked": bool(overrides.get("route_blocked")),
            "route_distance_km": round(dist_km, 3),
            "verified_landing_sites_count": len(sites),
            "source": "SIMULATED",
        }

    # ------------------------------------------------------------------
    # 5. Emergency Decision Engine
    # ------------------------------------------------------------------
    @classmethod
    def _build_scenario_evaluation(
        cls,
        emergency_type: str,
        scenario_key: Optional[str],
        battery: Dict[str, Any],
        weather: Dict[str, Any],
        health: Dict[str, Any],
        payload_info: Dict[str, Any],
        decision_res: Dict[str, Any],
        detour_route: Optional[List[List[float]]] = None,
    ) -> Dict[str, Any]:
        """Build structured, scenario-specific evaluation findings for UI & audit trail."""
        key = scenario_key or ""
        findings: List[Dict[str, str]] = []
        strategy = decision_res["decision"].replace("_", " ")
        title = EMERGENCY_TYPES.get(emergency_type, {}).get("label", emergency_type)

        if key == "sudden_battery_drop" or emergency_type == "BATTERY_CRITICAL":
            title = "Sudden Battery Drop"
            findings = [
                {"metric": "Remaining Battery", "value": f"{battery['initial_battery_pct']}% ({battery['available_wh']} Wh)"},
                {"metric": "Battery Status", "value": battery["status"]},
                {"metric": "Total Mission + 15% Reserve", "value": f"{battery['total_required_wh']} Wh"},
                {"metric": "Safe Return (RTB) Feasible", "value": "YES" if decision_res["rtb_option"]["feasible"] else "NO"},
            ]
            strategy = "Controlled Emergency Landing in Place" if decision_res["decision"] == "EMERGENCY_LANDING" else decision_res["decision"].replace("_", " ")
        elif key == "heavy_rainfall" or (emergency_type == "WEATHER_UNSAFE" and (weather["precipitation_mmh"] > 8.0 or weather["visibility_km"] < 3.0)):
            title = "Heavy Rainfall (14 mm/h)"
            findings = [
                {"metric": "Rainfall Intensity", "value": f"{weather['precipitation_mmh']} mm/h (cutoff: 8.0 mm/h)"},
                {"metric": "Visibility", "value": f"{weather['visibility_km']} km (min safe: 3.0 km)"},
                {"metric": "Weather Classification", "value": weather["risk_level"]},
                {"metric": "Safe Landing Assessment", "value": "Blocked — low visibility & wet surface hazard"},
            ]
            strategy = "Hold / Safe Landing Escalation (Low Visibility)"
        elif key == "strong_wind" or emergency_type == "WEATHER_UNSAFE":
            title = "Strong Wind (16.5 m/s)"
            findings = [
                {"metric": "Wind Speed / Gusts", "value": f"{weather['wind_speed_mps']} m/s / {weather['wind_gust_mps']} m/s (cutoff: 12.0 m/s)"},
                {"metric": "Weather Classification", "value": weather["risk_level"]},
                {"metric": "Headwind Energy Impact", "value": f"{battery['outbound_energy_wh']} Wh ({battery['estimated_flight_duration_min']} min)"},
                {"metric": "RTB / Diversion Status", "value": "RTB blocked by UNSAFE wind" if not decision_res["rtb_option"]["feasible"] else "RTB feasible"},
            ]
            strategy = "Abort Corridor Transit / Operator Escalation" if decision_res["decision"] == "CRITICAL_OPERATOR_INTERVENTION" else decision_res["decision"].replace("_", " ")
        elif key == "excessive_payload" or emergency_type == "PAYLOAD_OVERLOAD":
            title = "Excessive Payload"
            max_cap = payload_info.get("max_capacity_kg")
            findings = [
                {"metric": "Effective Cargo Weight", "value": f"{payload_info.get('effective_kg', 0):.2f} kg"},
                {"metric": "Drone Rated Capacity", "value": f"{max_cap:.2f} kg" if max_cap is not None else "N/A"},
                {"metric": "Overload Margin", "value": f"+{payload_info.get('excess_kg', 0):.2f} kg over limit" if payload_info.get("overloaded") else "Within limit"},
                {"metric": "Dispatch Gate", "value": "BLOCKED — Do not launch overloaded"},
            ]
            strategy = "Dispatch Blocked — Hold at Origin / Reduce Cargo"
        elif key == "motor_failure" or emergency_type == "MOTOR_FAILURE":
            title = "Motor Failure (Rotor #2)"
            findings = [
                {"metric": "Remaining Motor Health", "value": f"{health['motor_health_pct']}% (CRITICAL < 50%)"},
                {"metric": "Flight Stability", "value": f"{health['flight_stability_pct']}%"},
                {"metric": "Transit Safety", "value": "Unsafe — propulsion loss prohibits RTB/diversion"},
                {"metric": "Fault Flags", "value": ", ".join(health["faults"]) or "MOTOR_FAILURE"},
            ]
            strategy = "Immediate Controlled Emergency Landing & Operator Alert"
        elif key == "gps_loss" or emergency_type == "GPS_SIGNAL_LOST":
            title = "GPS Signal Loss"
            findings = [
                {"metric": "Satellite Link Quality", "value": f"{health['navigation_signal_pct']}% (CRITICAL < 40%)"},
                {"metric": "Alternate Navigation Strategy", "value": "INS / Visual Odometry Dead-Reckoning (SIMULATED)"},
                {"metric": "RTB Feasibility", "value": "YES — Hold altitude & return along compass track" if decision_res["rtb_option"]["feasible"] else "NO — Controlled descent"},
                {"metric": "Weather During Loss", "value": weather["risk_level"]},
            ]
            strategy = "Alternate Navigation: Dead-Reckoning RTB" if decision_res["rtb_option"]["feasible"] else "Hover & Controlled Emergency Landing"
        elif key == "communication_failure" or emergency_type == "COMMUNICATION_LOST":
            title = "Communication Failure"
            findings = [
                {"metric": "Command Uplink Signal", "value": f"{health['communication_signal_pct']}% (CRITICAL < 35%)"},
                {"metric": "Remote Control Status", "value": "UNAVAILABLE — Autonomous failsafe engaged"},
                {"metric": "Failsafe Behavior", "value": "Hold / Return-to-Base timer or auto-land escalation"},
                {"metric": "Diversion Verification", "value": "Unverified without operator telemetry link"},
            ]
            strategy = "Autonomous Failsafe & Critical Operator Intervention"
        elif key == "route_blockage" or emergency_type == "ROUTE_BLOCKED":
            title = "Route Blockage"
            detour_pts = len(detour_route) if detour_route else 0
            findings = [
                {"metric": "Corridor Status", "value": "BLOCKED — Simulated airspace restriction"},
                {"metric": "Alternate Detour Generated", "value": f"YES ({detour_pts} waypoints, SIMULATED preview)" if detour_pts >= 2 else "NO"},
                {"metric": "RTB Feasibility", "value": "YES" if decision_res["rtb_option"]["feasible"] else "NO"},
                {"metric": "Diversion Alternatives", "value": f"{sum(1 for d in decision_res['diversion_options'] if d['feasible'])} reachable verified sites"},
            ]
            strategy = "Simulated Lateral Detour or Return-to-Base"
        elif key == "excessive_vibration" or emergency_type == "EXCESSIVE_VIBRATION":
            title = "Excessive Vibration"
            findings = [
                {"metric": "Frame Oscillation", "value": f"{health['vibration_g']} g (safe max: 2.2 g)"},
                {"metric": "Propeller Condition", "value": f"{health['propeller_condition_pct']}% (degraded < 55%)"},
                {"metric": "Motor Health / Stability", "value": f"{health['motor_health_pct']}% / {health['flight_stability_pct']}%"},
                {"metric": "Structural Risk", "value": "HIGH — Imbalance risk; avoid sustained cruise"},
            ]
            strategy = "Precautionary Landing / Operator Maintenance Inspection"
        else:
            findings = [
                {"metric": "Battery Status", "value": f"{battery['status']} ({battery['initial_battery_pct']}%)"},
                {"metric": "Weather Risk", "value": weather["risk_level"]},
                {"metric": "Drone Health", "value": health["status"]},
                {"metric": "Decision", "value": strategy},
            ]

        return {
            "scenario_key": scenario_key,
            "title": title,
            "emergency_type": emergency_type,
            "strategy": strategy,
            "decision": decision_res["decision"],
            "rationale": decision_res["rationale"],
            "findings": findings,
            "is_simulated": True,
        }

    @classmethod
    def evaluate_emergency_options(
        cls,
        current_lat: float,
        current_lon: float,
        base_lat: float,
        base_lon: float,
        battery_wh: float,
        battery_cap_wh: float,
        cargo_weight_kg: float,
        cruise_speed_kmh: float,
        weather: Dict[str, Any],
        health: Dict[str, Any],
        emergency_type: str,
        payload_info: Optional[Dict[str, Any]] = None,
        dest_lat: Optional[float] = None,
        dest_lon: Optional[float] = None,
        scenario_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Honestly evaluate Return-to-Base, verified SafeDiversionLocation sites, and emergency landing."""
        reserve_wh = float(battery_cap_wh) * (MANDATORY_RESERVE_PCT / 100.0)
        faults = health.get("faults") or []
        vibration_fault = emergency_type == "EXCESSIVE_VIBRATION" or "EXCESSIVE_VIBRATION" in faults
        payload_overloaded = emergency_type == "PAYLOAD_OVERLOAD" or bool(payload_info and payload_info.get("overloaded"))
        hardware_disabled = emergency_type in ("MOTOR_FAILURE", "PROPELLER_DAMAGE", "TEMPERATURE_CRITICAL") or (
            health.get("status") == "FAULT" and "MOTOR_FAILURE" in faults
        )
        weather_unsafe = weather.get("risk_level") == "UNSAFE"
        heavy_rain = weather.get("precipitation_mmh", 0.0) > 8.0 or weather.get("visibility_km", 10.0) < 3.0
        comms_lost = emergency_type == "COMMUNICATION_LOST"
        gps_lost = emergency_type == "GPS_SIGNAL_LOST"
        route_blocked = emergency_type == "ROUTE_BLOCKED"

        # Option 1: Return to Base (pickup/origin)
        rtb_dist = haversine_distance(current_lat, current_lon, base_lat, base_lon)
        rtb_min = estimate_travel_time(rtb_dist, cruise_speed_kmh, weather.get("wind_speed_mps", 3.0))
        rtb_wh = estimate_energy_consumption(rtb_dist, rtb_min, cargo_weight_kg, cruise_speed_kmh, include_return_trip=False)
        rtb_feasible = (
            (not hardware_disabled)
            and (not vibration_fault)
            and (not weather_unsafe)
            and (not comms_lost)
            and (not payload_overloaded)
            and (battery_wh >= rtb_wh + reserve_wh)
        )
        rtb_option = {
            "action": "RETURN_TO_BASE",
            "label": "Return to Base (Pickup Origin)",
            "target_lat": round(base_lat, 7),
            "target_lon": round(base_lon, 7),
            "distance_km": round(rtb_dist, 3),
            "required_energy_wh": round(rtb_wh + reserve_wh, 2),
            "feasible": rtb_feasible,
            "reason": "Feasible within reserve limits." if rtb_feasible else (
                "Blocked by payload overload — hold at origin." if payload_overloaded else (
                    "Blocked by motor/thermal fault." if hardware_disabled else (
                        "Blocked by excessive frame vibration." if vibration_fault else (
                            "Blocked by heavy rainfall & low visibility." if (weather_unsafe and heavy_rain) else (
                                "Blocked by UNSAFE high wind." if weather_unsafe else (
                                    "Blocked by lost uplink." if comms_lost else "Insufficient energy + 15% reserve for RTB."
                                )
                            )
                        )
                    )
                )
            ),
        }

        # Option 2: Verified SafeDiversionLocation sites from DB/CSV (never invents hospitals/helipads!)
        sites = WeatherIntelligenceService.get_or_seed_diversion_locations()
        diversion_options: List[Dict[str, Any]] = []
        for s in sites:
            s_lat, s_lon = float(s.latitude), float(s.longitude)
            d_km = haversine_distance(current_lat, current_lon, s_lat, s_lon)
            d_min = estimate_travel_time(d_km, cruise_speed_kmh, weather.get("wind_speed_mps", 3.0))
            d_wh = estimate_energy_consumption(d_km, d_min, cargo_weight_kg, cruise_speed_kmh, include_return_trip=False)
            feasible = (
                (not hardware_disabled)
                and (not vibration_fault)
                and (not comms_lost)
                and (not payload_overloaded)
                and (not weather_unsafe)
                and (battery_wh >= d_wh + (reserve_wh * 0.5))
            )
            diversion_options.append({
                "id": s.id,
                "code": s.code,
                "name": s.name,
                "target_lat": s_lat,
                "target_lon": s_lon,
                "distance_km": round(d_km, 3),
                "required_energy_wh": round(d_wh, 2),
                "has_charging": bool(s.has_charging_station),
                "feasible": feasible,
                "source": "VERIFIED_DB_SITE",
            })
        diversion_options.sort(key=lambda x: x["distance_km"])
        reachable_div = [d for d in diversion_options if d["feasible"]]

        # Simulated alternate detour polyline for Route Blockage
        detour_route = None
        if route_blocked and dest_lat is not None and dest_lon is not None:
            detour_route = cls._generate_detour_route((base_lat, base_lon), (dest_lat, dest_lon), (current_lat, current_lon))

        # Option 3: Scenario-specific controlled decision selection (NEVER fabricate recovery!)
        if payload_overloaded:
            decision = "DISPATCH_BLOCKED"
            selected_site = {"target_lat": base_lat, "target_lon": base_lon, "name": "Hold at Pickup Origin"}
            excess = payload_info.get("excess_kg", 0.0) if payload_info else 0.0
            rationale = f"Payload overload (+{excess:.2f} kg over rated capacity). Dispatch blocked — reduce cargo weight or assign a heavier-lift drone."
        elif comms_lost:
            decision = "CRITICAL_OPERATOR_INTERVENTION"
            selected_site = None
            rationale = (
                f"Communication uplink dropped to {health.get('communication_signal_pct', 0)}%. "
                "Remote control unavailable; autonomous failsafe active — escalating to critical operator intervention."
            )
        elif hardware_disabled:
            decision = "CRITICAL_OPERATOR_INTERVENTION"
            selected_site = {"target_lat": current_lat, "target_lon": current_lon, "name": "Immediate Controlled Descent Zone"}
            rationale = (
                f"Motor/propulsion fault (motor health {health.get('motor_health_pct', 0)}%, stability {health.get('flight_stability_pct', 0)}%) "
                "prohibits safe transit — immediate controlled emergency landing & operator intervention required."
            )
        elif vibration_fault:
            decision = "EMERGENCY_LANDING"
            selected_site = {"target_lat": current_lat, "target_lon": current_lon, "name": "Precautionary Landing Zone"}
            rationale = (
                f"Excessive frame vibration ({health.get('vibration_g', 0)} g) and degraded propeller balance ({health.get('propeller_condition_pct', 0)}%). "
                "Sustained cruise unsafe — executing simulated precautionary emergency landing for structural inspection."
            )
        elif weather_unsafe and heavy_rain:
            decision = "CRITICAL_OPERATOR_INTERVENTION"
            selected_site = None
            rationale = (
                f"Heavy rainfall ({weather.get('precipitation_mmh', 0)} mm/h) and low visibility ({weather.get('visibility_km', 0)} km) "
                "exceed safe landing cutoffs — holding corridor and escalating to operator."
            )
        elif weather_unsafe:
            decision = "CRITICAL_OPERATOR_INTERVENTION"
            selected_site = None
            rationale = (
                f"Severe wind ({weather.get('wind_speed_mps', 0)} m/s, gusts {weather.get('wind_gust_mps', 0)} m/s) "
                "exceeds 12.0 m/s cutoff — RTB and verified diversions unsafe; escalating to operator."
            )
        elif gps_lost:
            if rtb_feasible:
                decision = "RETURN_TO_BASE"
                selected_site = {"target_lat": base_lat, "target_lon": base_lon, "name": "Dead-Reckoning RTB (Pickup Origin)"}
                rationale = (
                    f"GPS link degraded ({health.get('navigation_signal_pct', 0)}%). Switching to simulated INS/visual-odometry dead-reckoning "
                    "and executing Return-to-Base within battery reserve."
                )
            else:
                decision = "EMERGENCY_LANDING"
                selected_site = {"target_lat": current_lat, "target_lon": current_lon, "name": "Controlled Descent Zone"}
                rationale = (
                    f"GPS link degraded ({health.get('navigation_signal_pct', 0)}%) and RTB energy infeasible — "
                    "executing controlled simulated emergency landing."
                )
        elif route_blocked:
            if reachable_div:
                best = reachable_div[0]
                decision = "EMERGENCY_DIVERSION"
                selected_site = best
                rationale = f"Planned corridor blocked by airspace restriction. Alternate detour generated; diverting to verified site {best['name']} ({best['distance_km']} km)."
            elif rtb_feasible:
                decision = "RETURN_TO_BASE"
                selected_site = {"target_lat": base_lat, "target_lon": base_lon, "name": "Pickup Origin (RTB)"}
                rationale = "Planned corridor blocked by airspace restriction. Simulated lateral detour preview generated; Return-to-Base is feasible within reserve."
            else:
                decision = "CRITICAL_OPERATOR_INTERVENTION"
                selected_site = None
                rationale = "Planned corridor blocked and neither RTB nor verified diversions passed energy checks."
        elif emergency_type == "BATTERY_CRITICAL":
            if reachable_div:
                best = reachable_div[0]
                decision = "EMERGENCY_DIVERSION"
                selected_site = best
                rationale = f"Critical battery reserve: diverting immediately to nearest reachable verified site {best['name']} ({best['distance_km']} km)."
            elif rtb_feasible:
                decision = "RETURN_TO_BASE"
                selected_site = {"target_lat": base_lat, "target_lon": base_lon, "name": "Pickup Origin (RTB)"}
                rationale = "Critical battery level: destination aborted; Return-to-Base is still feasible with mandatory 15% reserve."
            elif battery_wh > 5.0:
                decision = "EMERGENCY_LANDING"
                selected_site = {"target_lat": current_lat, "target_lon": current_lon, "name": "Immediate Controlled Descent Zone"}
                rationale = "Insufficient energy to reach RTB or verified helipads with 15% reserve — executing simulated emergency landing in place."
            else:
                decision = "CRITICAL_OPERATOR_INTERVENTION"
                selected_site = None
                rationale = "Battery critically depleted — escalating to operator intervention."
        elif reachable_div:
            best = reachable_div[0]
            decision = "EMERGENCY_DIVERSION"
            selected_site = best
            rationale = f"Diverting to nearest reachable verified site: {best['name']} ({best['distance_km']} km)."
        elif rtb_feasible:
            decision = "RETURN_TO_BASE"
            selected_site = {"target_lat": base_lat, "target_lon": base_lon, "name": "Pickup Origin (RTB)"}
            rationale = "All checks nominal or recoverable; Return-to-Base passed energy, reserve, weather, and hardware checks."
        else:
            decision = "CRITICAL_OPERATOR_INTERVENTION"
            selected_site = None
            rationale = "No safe automated option passed configured energy, weather, or hardware checks. Escalating to operator."

        return {
            "decision": decision,
            "selected_site": selected_site,
            "rationale": rationale,
            "rtb_option": rtb_option,
            "diversion_options": diversion_options,
            "detour_route": detour_route,
            "detour_source": "SIMULATED_DETOUR_PREVIEW" if detour_route else None,
            "scenario_key": scenario_key,
        }

    @classmethod
    def trigger_emergency_event(
        cls,
        delivery_request_id: int,
        emergency_type: str,
        current_lat: Optional[float] = None,
        current_lon: Optional[float] = None,
        actor: Optional[User] = None,
        battery_pct_override: Optional[float] = None,
        extra_overrides: Optional[Dict[str, Any]] = None,
        is_simulated: bool = True,
        deduplicate: bool = True,
        scenario_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Classify, record, notify, and decide response for an emergency event (reuses RequestActivity)."""
        etype = str(emergency_type or "").strip().upper()
        if etype not in EMERGENCY_TYPES:
            raise ValueError(f"Unsupported emergency type '{etype}'.")

        req = db.session.get(DeliveryRequest, delivery_request_id)
        if not req:
            raise LookupError(f"Delivery request #{delivery_request_id} not found.")

        asgn = _get_active_assignment(req.id) or DroneAssignment.query.filter_by(delivery_request_id=req.id).order_by(DroneAssignment.id.desc()).first()
        drone = db.session.get(Drone, asgn.drone_id) if (asgn and asgn.drone_id) else None

        lat = float(current_lat) if current_lat is not None else float(req.pickup_latitude)
        lon = float(current_lon) if current_lon is not None else float(req.pickup_longitude)
        base_lat, base_lon = float(req.pickup_latitude), float(req.pickup_longitude)

        overrides = dict(extra_overrides or {})
        cap_wh = float(drone.battery_capacity_wh) if drone else 1000.0
        curr_wh = float(drone.current_battery_wh) if drone else 800.0
        if battery_pct_override is not None:
            curr_wh = cap_wh * (max(0.0, min(100.0, float(battery_pct_override))) / 100.0)
        elif "battery_pct" in overrides:
            curr_wh = cap_wh * (float(overrides["battery_pct"]) / 100.0)

        eff_payload = cls._effective_payload_kg(req, drone, overrides)
        max_cap = float(drone.maximum_payload_kg) if drone else None
        payload_info = {
            "base_kg": round(float(req.payload_weight_kg or 0.0), 2),
            "effective_kg": eff_payload,
            "max_capacity_kg": round(max_cap, 2) if max_cap is not None else None,
            "overloaded": bool(max_cap is not None and eff_payload > max_cap),
            "excess_kg": round(max(0.0, eff_payload - max_cap), 2) if max_cap is not None else 0.0,
        }

        weather = cls.assess_weather_risk([(lat, lon), (float(req.destination_latitude), float(req.destination_longitude))], request_id=req.id, extra_overrides=overrides)
        health = cls.evaluate_drone_health(drone, extra_overrides=overrides)
        battery = cls.predict_battery_mission(
            curr_wh, cap_wh, eff_payload,
            haversine_distance(lat, lon, float(req.destination_latitude), float(req.destination_longitude)),
            float(drone.cruise_speed_kmh) if drone else 60.0,
            weather["wind_speed_mps"],
            return_distance_km=haversine_distance(lat, lon, base_lat, base_lon),
        )
        decision_res = cls.evaluate_emergency_options(
            lat, lon, base_lat, base_lon, curr_wh, cap_wh,
            eff_payload,
            float(drone.cruise_speed_kmh) if drone else 60.0,
            weather, health, etype,
            payload_info=payload_info,
            dest_lat=float(req.destination_latitude),
            dest_lon=float(req.destination_longitude),
            scenario_key=scenario_key,
        )
        scenario_eval = cls._build_scenario_evaluation(
            etype, scenario_key, battery, weather, health, payload_info, decision_res,
            detour_route=decision_res.get("detour_route"),
        )
        meta_info = EMERGENCY_TYPES[etype]
        event_label = DEV_TEST_SCENARIOS[scenario_key]["label"] if (scenario_key and scenario_key in DEV_TEST_SCENARIOS) else meta_info["label"]
        severity = "CRITICAL" if decision_res["decision"] == "CRITICAL_OPERATOR_INTERVENTION" else meta_info["default_severity"]

        # Deduplicate repeated telemetry alerts within cooldown window (scoped by scenario_key when provided!)
        if deduplicate:
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=INCIDENT_DEDUP_WINDOW_MINUTES)
            recents = RequestActivity.query.filter(
                RequestActivity.delivery_request_id == req.id,
                RequestActivity.action == f"EMERGENCY_{etype}",
                RequestActivity.created_at >= cutoff,
            ).order_by(RequestActivity.created_at.desc()).all()
            for r in recents:
                if not scenario_key or r.get_metadata().get("scenario_key") == scenario_key:
                    return {"deduplicated": True, "incident": cls._serialize_incident(r)}

        incident_meta = {
            "emergency_type": etype,
            "scenario_key": scenario_key,
            "scenario_label": event_label,
            "severity": severity,
            "decision": decision_res["decision"],
            "rationale": decision_res["rationale"],
            "selected_site": decision_res["selected_site"],
            "rtb_option": decision_res["rtb_option"],
            "diversion_options": decision_res["diversion_options"],
            "detour_route": decision_res.get("detour_route"),
            "position": {"latitude": round(lat, 7), "longitude": round(lon, 7)},
            "drone_code": drone.drone_code if drone else None,
            "payload": payload_info,
            "battery": battery,
            "weather": weather,
            "health": health,
            "scenario_evaluation": scenario_eval,
            "resolved": False,
            "is_simulated": bool(is_simulated),
        }

        act = RequestActivity(
            delivery_request_id=req.id,
            actor_id=(actor.id if actor and getattr(actor, "id", None) and actor.id > 0 else None),
            actor_role=(actor.role if actor else "SYSTEM"),
            from_status=req.status,
            to_status=req.status,  # Never mark emergency-landed delivery as DELIVERED or corrupt real status in simulation!
            action=f"EMERGENCY_{etype}",
            reason=f"{'[SIMULATED] ' if is_simulated else ''}{event_label}: {decision_res['rationale']}"[:250],
            metadata=incident_meta,
        )
        db.session.add(act)

        # In real (non-simulated-scenario) emergency on an operational drone, mark affected drone appropriately
        if not is_simulated and drone:
            if etype in ("MOTOR_FAILURE", "PROPELLER_DAMAGE", "EXCESSIVE_VIBRATION", "TEMPERATURE_CRITICAL"):
                drone.status = DroneStatus.MAINTENANCE.value
            elif etype == "BATTERY_CRITICAL":
                drone.status = DroneStatus.CHARGING.value

        db.session.commit()

        # Notify operators/admins (deduplicated) without leaking to unrelated requesters
        tag = "[SIMULATED] " if is_simulated else ""
        NotificationService.create_notification(
            target_role=UserRole.OPERATOR.value,
            delivery_request_id=req.id,
            notification_type="EMERGENCY_DIVERSION" if decision_res["decision"] == "EMERGENCY_DIVERSION" else "WEATHER_DETERIORATION" if etype == "WEATHER_UNSAFE" else "SYSTEM",
            title=f"{tag}{severity}: {meta_info['label']} (DR#{req.id})",
            message=f"{decision_res['rationale']} Drone: {drone.drone_code if drone else 'Unassigned'}.",
            severity="DANGER" if severity == "CRITICAL" else "WARNING",
        )
        if req.requester_id:
            NotificationService.create_notification(
                user_id=req.requester_id,
                delivery_request_id=req.id,
                notification_type="DELIVERY_DELAY",
                title=f"{tag}Safety Notice for Delivery #{req.id}",
                message=f"An operational safety event ({meta_info['label']}) is under review. Decision: {decision_res['decision'].replace('_', ' ')}.",
                severity="WARNING",
            )

        return {"deduplicated": False, "incident": cls._serialize_incident(act)}

    @classmethod
    def resolve_incident(cls, activity_id: int, actor: User, note: str = "Reviewed and resolved by operator.") -> Dict[str, Any]:
        orig = db.session.get(RequestActivity, activity_id)
        if not orig or not str(orig.action).startswith("EMERGENCY_"):
            raise LookupError(f"Emergency incident #{activity_id} not found.")

        meta = orig.get_metadata()
        meta["resolved"] = True
        meta["resolved_at"] = datetime.now(timezone.utc).isoformat()
        meta["resolved_by"] = getattr(actor, "full_name", "Operator")
        meta["resolution_note"] = note
        orig.metadata_json = json.dumps(meta)

        db.session.add(RequestActivity(
            delivery_request_id=orig.delivery_request_id,
            actor_id=(actor.id if getattr(actor, "id", None) and actor.id > 0 else None),
            actor_role=actor.role,
            from_status=orig.to_status,
            to_status=orig.to_status,
            action="EMERGENCY_RESOLVED",
            reason=f"Resolved incident #{orig.id} ({orig.action}): {note}"[:250],
            metadata={"resolved_incident_id": orig.id, "is_simulated": meta.get("is_simulated", True)},
        ))
        db.session.commit()
        return cls._serialize_incident(orig)

    # ------------------------------------------------------------------
    # 6. Recovery & Reassignment Plan (reuses DeliveryRecoveryService helpers)
    # ------------------------------------------------------------------
    @classmethod
    def build_reassignment_plan(cls, delivery_request_id: int) -> Dict[str, Any]:
        """Evaluate whether another available drone can safely take over after an emergency."""
        req = db.session.get(DeliveryRequest, delivery_request_id)
        if not req:
            raise LookupError(f"Delivery request #{delivery_request_id} not found.")

        route = _get_valid_feasible_route(req.id)
        available = _find_available_drones()
        candidates = []
        for d in available:
            preflight = cls.evaluate_preflight_safety(req, d, route=route)
            candidates.append({
                "drone_id": d.id,
                "drone_code": d.drone_code,
                "model_name": d.model_name,
                "max_payload_kg": float(d.maximum_payload_kg),
                "battery_pct": preflight["battery"]["initial_battery_pct"],
                "approved": preflight["approved"],
                "blocking_reasons": preflight["blocking_reasons"],
            })

        best_drone = None
        note = "No saved feasible route available; fallback pre-flight check evaluated."
        if route is not None:
            best_drone, note = _pick_best_drone_for_request(req, route, available)
        else:
            approved_cands = [c for c in candidates if c["approved"]]
            if approved_cands:
                approved_cands.sort(key=lambda c: (c["max_payload_kg"], -c["battery_pct"]))
                best_code = approved_cands[0]["drone_code"]
                best_drone = next((d for d in available if d.drone_code == best_code), None)
                note = f"Fallback pre-flight passed for {best_code} (no persisted waypoint route linked yet)."
            elif not available:
                note = "No available drones currently free for dispatch."
            else:
                note = "No available drone passed pre-flight safety checks."

        return {
            "delivery_request_id": req.id,
            "current_status": req.status,
            "can_reassign": bool(best_drone),
            "recommended_drone_code": best_drone.drone_code if best_drone else None,
            "reason": note,
            "candidates": candidates,
        }

    # ------------------------------------------------------------------
    # 7. Dashboard Summary, Filters & Map Data
    # ------------------------------------------------------------------
    @classmethod
    def _serialize_incident(cls, act: RequestActivity) -> Dict[str, Any]:
        m = act.get_metadata()
        return {
            "id": act.id,
            "delivery_request_id": act.delivery_request_id,
            "action": act.action,
            "emergency_type": m.get("emergency_type") or act.action.replace("EMERGENCY_", ""),
            "scenario_key": m.get("scenario_key"),
            "scenario_label": m.get("scenario_label") or EMERGENCY_TYPES.get(m.get("emergency_type", ""), {}).get("label") or act.action.replace("EMERGENCY_", "").replace("_", " "),
            "severity": m.get("severity", "HIGH"),
            "decision": m.get("decision", "REVIEW"),
            "rationale": m.get("rationale") or act.reason,
            "drone_code": m.get("drone_code") or "Unassigned",
            "position": m.get("position"),
            "selected_site": m.get("selected_site"),
            "resolved": bool(m.get("resolved", False)),
            "is_simulated": bool(m.get("is_simulated", True)),
            "reason": act.reason,
            "created_at": act.created_at.strftime("%Y-%m-%d %H:%M UTC") if act.created_at else "-",
            "metadata": m,
        }

    @classmethod
    def get_emergency_dashboard_data(
        cls,
        user: User,
        severity_filter: str = "ALL",
        category_filter: str = "ALL",
        drone_filter: str = "ALL",
        delivery_filter: str = "",
    ) -> Dict[str, Any]:
        q = RequestActivity.query.filter(RequestActivity.action.like("EMERGENCY_%")).filter(
            RequestActivity.action != "EMERGENCY_RESOLVED"
        )
        # Strict requester isolation (except public demo sees Vizag #66)
        if user.role == UserRole.REQUESTER.value:
            if getattr(user, "is_public_demo", False):
                vizag = DeliveryRequest.query.filter_by(request_reference="DEMO-VIZAG-001").first()
                allowed_ids = [r.id for r in DeliveryRequest.query.filter_by(requester_id=user.id).all()]
                if vizag:
                    allowed_ids.append(vizag.id)
                q = q.filter(RequestActivity.delivery_request_id.in_(allowed_ids or [-1]))
            else:
                own_ids = [r.id for r in DeliveryRequest.query.filter_by(requester_id=user.id).all()]
                q = q.filter(RequestActivity.delivery_request_id.in_(own_ids or [-1]))

        rows = q.order_by(RequestActivity.created_at.desc()).all()
        all_incidents = [cls._serialize_incident(r) for r in rows]

        # Summary KPIs across scoped incidents + drones
        active_list = [i for i in all_incidents if not i["resolved"]]
        drones_attention = Drone.query.filter(
            Drone.is_decommissioned.is_(False),
            db.or_(
                Drone.status == DroneStatus.MAINTENANCE.value,
                Drone.current_battery_wh < (Drone.battery_capacity_wh * 0.25),
            ),
        ).count()

        summary = {
            "active_emergencies": len(active_list),
            "critical_alerts": sum(1 for i in active_list if i["severity"] == "CRITICAL"),
            "drones_attention": drones_attention,
            "battery_risk": sum(1 for i in all_incidents if i["emergency_type"] == "BATTERY_CRITICAL"),
            "weather_risk": sum(1 for i in all_incidents if i["emergency_type"] == "WEATHER_UNSAFE"),
            "diversions": sum(1 for i in all_incidents if i["decision"] == "EMERGENCY_DIVERSION"),
            "emergency_landings": sum(1 for i in all_incidents if i["decision"] == "EMERGENCY_LANDING"),
            "rtb_events": sum(1 for i in all_incidents if i["decision"] == "RETURN_TO_BASE"),
            "resolved_incidents": sum(1 for i in all_incidents if i["resolved"]),
            "total_incidents": len(all_incidents),
        }

        filtered = all_incidents
        if severity_filter and severity_filter.upper() != "ALL":
            filtered = [i for i in filtered if i["severity"] == severity_filter.upper()]
        if category_filter and category_filter.upper() != "ALL":
            filtered = [i for i in filtered if i["emergency_type"] == category_filter.upper()]
        if drone_filter and drone_filter.upper() != "ALL":
            filtered = [i for i in filtered if (i["drone_code"] or "").upper() == drone_filter.upper()]
        if delivery_filter and str(delivery_filter).strip().isdigit():
            did = int(delivery_filter.strip())
            filtered = [i for i in filtered if i["delivery_request_id"] == did]

        return {
            "summary": summary,
            "incidents": filtered,
            "all_incidents": all_incidents,
            "active_scenarios": list(_ACTIVE_SIM_SCENARIOS.values()),
            "verified_landing_sites": [s.to_dict() for s in WeatherIntelligenceService.get_or_seed_diversion_locations()],
            "drone_codes": sorted({d.drone_code for d in Drone.query.filter_by(is_decommissioned=False).all()}),
            "emergency_types": EMERGENCY_TYPES,
            "dev_scenarios": DEV_TEST_SCENARIOS,
        }

    @classmethod
    def get_emergency_map_data(cls, request_id: int) -> Dict[str, Any]:
        req = db.session.get(DeliveryRequest, request_id)
        if not req:
            raise LookupError(f"Delivery request #{request_id} not found.")
        asgn = _get_active_assignment(req.id) or DroneAssignment.query.filter_by(delivery_request_id=req.id).order_by(DroneAssignment.id.desc()).first()
        drone = db.session.get(Drone, asgn.drone_id) if (asgn and asgn.drone_id) else None
        route = _get_valid_feasible_route(req.id)
        wps = []
        if route:
            wps = [
                [float(w.latitude), float(w.longitude)]
                for w in RouteWaypoint.query.filter_by(route_id=route.id).order_by(RouteWaypoint.sequence_number.asc()).all()
            ]
        if not wps:
            wps = [[float(req.pickup_latitude), float(req.pickup_longitude)], [float(req.destination_latitude), float(req.destination_longitude)]]

        mid_idx = len(wps) // 2
        curr_lat, curr_lon = wps[mid_idx][0], wps[mid_idx][1]
        overrides = cls._merged_overrides()
        active_list = list(_ACTIVE_SIM_SCENARIOS.values())
        active_scenario_key = active_list[-1]["key"] if active_list else None

        eff_payload = cls._effective_payload_kg(req, drone, overrides)
        max_cap = float(drone.maximum_payload_kg) if drone else None
        payload_info = {
            "base_kg": round(float(req.payload_weight_kg or 0.0), 2),
            "effective_kg": eff_payload,
            "max_capacity_kg": round(max_cap, 2) if max_cap is not None else None,
            "overloaded": bool(max_cap is not None and eff_payload > max_cap),
            "excess_kg": round(max(0.0, eff_payload - max_cap), 2) if max_cap is not None else 0.0,
        }

        weather = cls.assess_weather_risk([(curr_lat, curr_lon)], request_id=req.id, extra_overrides=overrides)
        health = cls.evaluate_drone_health(drone, extra_overrides=overrides)
        cap_wh = float(drone.battery_capacity_wh) if drone else 1000.0
        curr_wh = float(drone.current_battery_wh) if drone else 800.0
        if "battery_pct" in overrides:
            curr_wh = cap_wh * (float(overrides["battery_pct"]) / 100.0)

        battery = cls.predict_battery_mission(
            curr_wh, cap_wh, eff_payload,
            float(route.estimated_distance_km) if route and route.estimated_distance_km else haversine_distance(wps[0][0], wps[0][1], wps[-1][0], wps[-1][1]),
            float(drone.cruise_speed_kmh) if drone else 60.0,
            weather["wind_speed_mps"],
            return_distance_km=haversine_distance(curr_lat, curr_lon, float(req.pickup_latitude), float(req.pickup_longitude)),
        )

        # Derive exact active emergency type from scenario or detected conditions
        if active_scenario_key and active_scenario_key in DEV_TEST_SCENARIOS:
            detected_etype = DEV_TEST_SCENARIOS[active_scenario_key]["emergency_type"]
        elif payload_info["overloaded"]:
            detected_etype = "PAYLOAD_OVERLOAD"
        elif "COMMUNICATION_LOST" in health["faults"]:
            detected_etype = "COMMUNICATION_LOST"
        elif "MOTOR_FAILURE" in health["faults"]:
            detected_etype = "MOTOR_FAILURE"
        elif "EXCESSIVE_VIBRATION" in health["faults"]:
            detected_etype = "EXCESSIVE_VIBRATION"
        elif "GPS_SIGNAL_LOST" in health["faults"]:
            detected_etype = "GPS_SIGNAL_LOST"
        elif overrides.get("route_blocked"):
            detected_etype = "ROUTE_BLOCKED"
        elif weather["risk_level"] == "UNSAFE":
            detected_etype = "WEATHER_UNSAFE"
        elif battery["status"] in ("INSUFFICIENT ENERGY", "CRITICAL BATTERY"):
            detected_etype = "BATTERY_CRITICAL"
        else:
            detected_etype = "UNEXPECTED_FLIGHT_DEVIATION"

        # If overloaded at pre-flight, show drone held at pickup origin
        display_pos = [float(req.pickup_latitude), float(req.pickup_longitude)] if payload_info["overloaded"] else [curr_lat, curr_lon]

        options = cls.evaluate_emergency_options(
            display_pos[0], display_pos[1],
            float(req.pickup_latitude), float(req.pickup_longitude),
            curr_wh, cap_wh, eff_payload,
            float(drone.cruise_speed_kmh) if drone else 60.0,
            weather, health,
            detected_etype,
            payload_info=payload_info,
            dest_lat=float(req.destination_latitude),
            dest_lon=float(req.destination_longitude),
            scenario_key=active_scenario_key,
        )
        scenario_eval = None
        if active_scenario_key:
            scenario_eval = cls._build_scenario_evaluation(
                detected_etype, active_scenario_key, battery, weather, health, payload_info, options,
                detour_route=options.get("detour_route"),
            )

        incidents = [
            cls._serialize_incident(a)
            for a in RequestActivity.query.filter_by(delivery_request_id=req.id).filter(RequestActivity.action.like("EMERGENCY_%"), RequestActivity.action != "EMERGENCY_RESOLVED").order_by(RequestActivity.created_at.desc()).all()
        ]
        return {
            "delivery_request_id": req.id,
            "reference": getattr(req, "request_reference", f"DR#{req.id}"),
            "drone_code": drone.drone_code if drone else "UNASSIGNED",
            "pickup": [float(req.pickup_latitude), float(req.pickup_longitude)],
            "destination": [float(req.destination_latitude), float(req.destination_longitude)],
            "current_position": display_pos,
            "blocked_point": [curr_lat, curr_lon] if overrides.get("route_blocked") else None,
            "route_waypoints": wps,
            "route_blocked": bool(overrides.get("route_blocked")),
            "active_scenario_key": active_scenario_key,
            "active_scenarios": active_list,
            "payload": payload_info,
            "weather": weather,
            "health": health,
            "battery": battery,
            "options": options,
            "scenario_evaluation": scenario_eval,
            "incidents": incidents,
        }
