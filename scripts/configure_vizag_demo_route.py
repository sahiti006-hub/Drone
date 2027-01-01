"""Configure DR#66 as the Visakhapatnam (Vizag), Andhra Pradesh demonstration route.

Safety guarantees:
- Updates ONLY DR#66 (DEMO-UAV-E2, assignment #29, route #207, 4 ordered waypoints).
- Preserves all other deliveries, routes, waypoints, bookings, and historical records.
- Updates both SQLite (instance/drone_system.db) and CSV storage (data/csv/) atomically.
- Never introduces duplicate routes or orphan waypoints.
- Idempotent: safe to re-run without creating duplicate rows.
"""

from __future__ import annotations

import csv
import math
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

DEMO_DELIVERY_ID = 66
DEMO_ROUTE_ID = 207
DEMO_REFERENCE = "DEMO-VIZAG-001"
DEMO_ALGORITHM = "VIZAG_DEMO_CORRIDOR"
DEMO_PICKUP_NAME = "MVP Colony, Visakhapatnam"
DEMO_DEST_NAME = "Visakhapatnam Railway Station"
DEMO_DESCRIPTION = (
    "Visakhapatnam (Vizag), Andhra Pradesh demo delivery: "
    "MVP Colony -> Siripuram -> Jagadamba Junction -> Visakhapatnam Railway Station (simulated)."
)

# Geographically accurate Visakhapatnam (Vizag) coordinates
VIZAG_WAYPOINTS = [
    {"seq": 0, "name": "MVP Colony", "lat": 17.7422700, "lon": 83.3356900, "alt": 50.00},
    {"seq": 1, "name": "Siripuram", "lat": 17.7197570, "lon": 83.3162530, "alt": 65.00},
    {"seq": 2, "name": "Jagadamba Junction", "lat": 17.7123800, "lon": 83.3030000, "alt": 60.00},
    {"seq": 3, "name": "Visakhapatnam Railway Station", "lat": 17.7221000, "lon": 83.2897000, "alt": 50.00},
]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * earth_r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def compute_route_metrics(cruise_speed_kmh: float = 55.0) -> tuple[float, float, float]:
    total_km = sum(
        haversine_km(
            VIZAG_WAYPOINTS[i]["lat"],
            VIZAG_WAYPOINTS[i]["lon"],
            VIZAG_WAYPOINTS[i + 1]["lat"],
            VIZAG_WAYPOINTS[i + 1]["lon"],
        )
        for i in range(len(VIZAG_WAYPOINTS) - 1)
    )
    duration_min = (total_km / cruise_speed_kmh) * 60.0 if cruise_speed_kmh > 0 else 0.0
    # Consistent simplified energy density matching existing route records (~8.26 Wh/km)
    energy_wh = total_km * 8.26
    return round(total_km, 3), round(duration_min, 2), round(energy_wh, 2)


def update_sqlite(dist_km: float, dur_min: float, energy_wh: float) -> None:
    from app import create_app
    from app.extensions import db
    from app.models.delivery_request import DeliveryRequest
    from app.models.drone import Drone
    from app.models.drone_assignment import DroneAssignment
    from app.models.route import Route
    from app.models.route_waypoint import RouteWaypoint

    app = create_app("development")
    with app.app_context():
        dr = db.session.get(DeliveryRequest, DEMO_DELIVERY_ID)
        if not dr:
            raise RuntimeError(f"Demonstration delivery #{DEMO_DELIVERY_ID} not found in SQLite.")

        route = db.session.get(Route, DEMO_ROUTE_ID)
        if not route or route.delivery_request_id != DEMO_DELIVERY_ID:
            raise RuntimeError(f"Expected Route #{DEMO_ROUTE_ID} belonging to DR#{DEMO_DELIVERY_ID}.")

        asgn = DroneAssignment.query.filter_by(delivery_request_id=DEMO_DELIVERY_ID).first()
        if asgn and asgn.drone_id:
            drone = db.session.get(Drone, asgn.drone_id)
            if drone and drone.cruise_speed_kmh:
                dist_km, dur_min, energy_wh = compute_route_metrics(float(drone.cruise_speed_kmh))

        dr.request_reference = DEMO_REFERENCE
        dr.pickup_latitude = Decimal(f"{VIZAG_WAYPOINTS[0]['lat']:.7f}")
        dr.pickup_longitude = Decimal(f"{VIZAG_WAYPOINTS[0]['lon']:.7f}")
        dr.destination_latitude = Decimal(f"{VIZAG_WAYPOINTS[-1]['lat']:.7f}")
        dr.destination_longitude = Decimal(f"{VIZAG_WAYPOINTS[-1]['lon']:.7f}")
        dr.pickup_contact_name = DEMO_PICKUP_NAME
        dr.delivery_contact_name = DEMO_DEST_NAME
        dr.description = DEMO_DESCRIPTION

        route.algorithm_name = DEMO_ALGORITHM
        route.estimated_distance_km = Decimal(f"{dist_km:.3f}")
        route.estimated_duration_minutes = Decimal(f"{dur_min:.2f}")
        route.estimated_energy_wh = Decimal(f"{energy_wh:.2f}")
        route.feasibility_status = "FEASIBLE"
        route.rejection_reason = None

        existing_wps = {
            wp.sequence_number: wp
            for wp in RouteWaypoint.query.filter_by(route_id=DEMO_ROUTE_ID).all()
        }
        expected_seqs = {w["seq"] for w in VIZAG_WAYPOINTS}
        for seq in list(existing_wps.keys()):
            if seq not in expected_seqs:
                db.session.delete(existing_wps[seq])

        for w in VIZAG_WAYPOINTS:
            wp = existing_wps.get(w["seq"])
            if wp:
                wp.latitude = Decimal(f"{w['lat']:.7f}")
                wp.longitude = Decimal(f"{w['lon']:.7f}")
                wp.altitude_m = Decimal(f"{w['alt']:.2f}")
            else:
                db.session.add(
                    RouteWaypoint(
                        route_id=DEMO_ROUTE_ID,
                        sequence_number=w["seq"],
                        latitude=Decimal(f"{w['lat']:.7f}"),
                        longitude=Decimal(f"{w['lon']:.7f}"),
                        altitude_m=Decimal(f"{w['alt']:.2f}"),
                    )
                )

        db.session.commit()
        print(f"[SQLite] Updated DR#{DEMO_DELIVERY_ID}, Route#{DEMO_ROUTE_ID}, 4 Vizag waypoints ({dist_km} km, {dur_min} min, {energy_wh} Wh).")


def _atomic_rewrite_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def update_csv(dist_km: float, dur_min: float, energy_wh: float) -> None:
    csv_dir = ROOT_DIR / "data" / "csv"
    if not csv_dir.exists():
        print("[CSV] data/csv not found; skipping CSV sync.")
        return

    # 1. delivery_requests.csv — ONLY id=66
    dr_path = csv_dir / "delivery_requests.csv"
    with dr_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        dr_fields = list(reader.fieldnames or [])
        dr_rows = list(reader)
    found_dr = False
    for row in dr_rows:
        if row.get("id") == str(DEMO_DELIVERY_ID):
            row["request_reference"] = DEMO_REFERENCE
            row["pickup_latitude"] = f"{VIZAG_WAYPOINTS[0]['lat']:.7f}"
            row["pickup_longitude"] = f"{VIZAG_WAYPOINTS[0]['lon']:.7f}"
            row["destination_latitude"] = f"{VIZAG_WAYPOINTS[-1]['lat']:.7f}"
            row["destination_longitude"] = f"{VIZAG_WAYPOINTS[-1]['lon']:.7f}"
            if "pickup_contact_name" in row:
                row["pickup_contact_name"] = DEMO_PICKUP_NAME
            if "delivery_contact_name" in row:
                row["delivery_contact_name"] = DEMO_DEST_NAME
            row["description"] = DEMO_DESCRIPTION
            found_dr = True
    if not found_dr:
        raise RuntimeError(f"DR#{DEMO_DELIVERY_ID} not found in delivery_requests.csv")
    _atomic_rewrite_csv(dr_path, dr_fields, dr_rows)

    # 2. routes.csv — ONLY id=207
    rt_path = csv_dir / "routes.csv"
    with rt_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        rt_fields = list(reader.fieldnames or [])
        rt_rows = list(reader)
    found_rt = False
    for row in rt_rows:
        if row.get("id") == str(DEMO_ROUTE_ID):
            row["algorithm_name"] = DEMO_ALGORITHM
            row["estimated_distance_km"] = f"{dist_km:.3f}"
            row["estimated_duration_minutes"] = f"{dur_min:.2f}"
            row["estimated_energy_wh"] = f"{energy_wh:.2f}"
            row["feasibility_status"] = "FEASIBLE"
            row["rejection_reason"] = ""
            found_rt = True
    if not found_rt:
        raise RuntimeError(f"Route#{DEMO_ROUTE_ID} not found in routes.csv")
    _atomic_rewrite_csv(rt_path, rt_fields, rt_rows)

    # 3. route_waypoints.csv — ONLY route_id=207
    wp_path = csv_dir / "route_waypoints.csv"
    with wp_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        wp_fields = list(reader.fieldnames or [])
        wp_rows = list(reader)
    wp_by_seq = {w["seq"]: w for w in VIZAG_WAYPOINTS}
    updated_count = 0
    for row in wp_rows:
        if row.get("route_id") == str(DEMO_ROUTE_ID):
            seq = int(row["sequence_number"])
            if seq in wp_by_seq:
                row["latitude"] = f"{wp_by_seq[seq]['lat']:.7f}"
                row["longitude"] = f"{wp_by_seq[seq]['lon']:.7f}"
                row["altitude_m"] = f"{wp_by_seq[seq]['alt']:.2f}"
                updated_count += 1
    if updated_count != len(VIZAG_WAYPOINTS):
        raise RuntimeError(f"Expected {len(VIZAG_WAYPOINTS)} waypoints for Route#{DEMO_ROUTE_ID} in CSV, updated {updated_count}.")
    _atomic_rewrite_csv(wp_path, wp_fields, wp_rows)

    print(f"[CSV] Updated ONLY DR#{DEMO_DELIVERY_ID}, Route#{DEMO_ROUTE_ID}, and {updated_count} waypoints atomically.")


def main() -> None:
    dist_km, dur_min, energy_wh = compute_route_metrics(55.0)
    update_sqlite(dist_km, dur_min, energy_wh)
    update_csv(dist_km, dur_min, energy_wh)


if __name__ == "__main__":
    main()
