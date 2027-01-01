"""Tests verifying the Visakhapatnam (Vizag) demonstration route and default map configuration."""

import csv
from pathlib import Path

from app import create_app
from app.extensions import db
from app.models.delivery_request import DeliveryRequest
from app.models.route import Route
from app.models.route_waypoint import RouteWaypoint

EXPECTED_VIZAG_POINTS = [
    (0, 17.7422700, 83.3356900, "MVP Colony"),
    (1, 17.7197570, 83.3162530, "Siripuram"),
    (2, 17.7123800, 83.3030000, "Jagadamba Junction"),
    (3, 17.7221000, 83.2897000, "Visakhapatnam Railway Station"),
]


def test_live_tracker_default_center_is_visakhapatnam():
    """Leaflet default map center in live_delivery_tracker.js must be Visakhapatnam (17.6868, 83.2185)."""
    js_path = Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "live_delivery_tracker.js"
    js_text = js_path.read_text(encoding="utf-8")
    assert "17.6868" in js_text
    assert "83.2185" in js_text
    assert "12.9716, 77.5946" not in js_text


def test_sqlite_demo_delivery_66_is_vizag_with_no_duplicates():
    """DR#66 and Route#207 in local SQLite use exact Vizag coordinates with zero duplicate/orphan waypoints."""
    dev_app = create_app("development")
    with dev_app.app_context():
        dr = db.session.get(DeliveryRequest, 66)
        assert dr is not None
        assert dr.request_reference == "DEMO-VIZAG-001"
        assert abs(float(dr.pickup_latitude) - 17.74227) < 1e-5
        assert abs(float(dr.pickup_longitude) - 83.33569) < 1e-5
        assert abs(float(dr.destination_latitude) - 17.72210) < 1e-5
        assert abs(float(dr.destination_longitude) - 83.28970) < 1e-5

        route = db.session.get(Route, 207)
        assert route is not None
        assert route.algorithm_name == "VIZAG_DEMO_CORRIDOR"
        assert 6.5 <= float(route.estimated_distance_km) <= 6.8

        wps = RouteWaypoint.query.filter_by(route_id=207).order_by(RouteWaypoint.sequence_number).all()
        assert len(wps) == 4
        for wp, (seq, lat, lon, _name) in zip(wps, EXPECTED_VIZAG_POINTS):
            assert wp.sequence_number == seq
            assert abs(float(wp.latitude) - lat) < 1e-5
            assert abs(float(wp.longitude) - lon) < 1e-5

        # Unrelated deliveries remain completely untouched (e.g. DR#67 stays Hyderabad, DR#75 stays Bengaluru)
        dr67 = db.session.get(DeliveryRequest, 67)
        assert dr67 is not None and abs(float(dr67.pickup_latitude) - 17.385044) < 1e-4
        dr75 = db.session.get(DeliveryRequest, 75)
        assert dr75 is not None and abs(float(dr75.pickup_latitude) - 12.9716) < 1e-4


def test_csv_demo_delivery_66_matches_vizag_route():
    """CSV storage backend has identical Vizag coordinates for DR#66 and Route#207."""
    csv_dir = Path(__file__).resolve().parent.parent / "data" / "csv"
    with (csv_dir / "delivery_requests.csv").open(encoding="utf-8") as f:
        dr66 = next(r for r in csv.DictReader(f) if r["id"] == "66")
    assert dr66["request_reference"] == "DEMO-VIZAG-001"
    assert abs(float(dr66["pickup_latitude"]) - 17.74227) < 1e-5
    assert abs(float(dr66["destination_longitude"]) - 83.28970) < 1e-5

    with (csv_dir / "routes.csv").open(encoding="utf-8") as f:
        r207 = next(r for r in csv.DictReader(f) if r["id"] == "207")
    assert r207["algorithm_name"] == "VIZAG_DEMO_CORRIDOR"
    assert 6.5 <= float(r207["estimated_distance_km"]) <= 6.8

    with (csv_dir / "route_waypoints.csv").open(encoding="utf-8") as f:
        wps = sorted(
            [r for r in csv.DictReader(f) if r["route_id"] == "207"],
            key=lambda r: int(r["sequence_number"]),
        )
    assert len(wps) == 4
    for wp, (seq, lat, lon, _name) in zip(wps, EXPECTED_VIZAG_POINTS):
        assert int(wp["sequence_number"]) == seq
        assert abs(float(wp["latitude"]) - lat) < 1e-5
        assert abs(float(wp["longitude"]) - lon) < 1e-5


def test_default_track_deliveries_selects_vizag_demo(client, monkeypatch):
    """Opening /analytics/deliveries defaults to DR#66 (Visakhapatnam, Andhra Pradesh) with landmark names."""
    import json

    cfg_path = Path(__file__).resolve().parent.parent / "dev_auth.local.json"
    if not cfg_path.exists():
        return
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")

    dev_app = create_app("development")
    dev_app.config["WTF_CSRF_ENABLED"] = False
    c = dev_app.test_client()
    assert c.post(
        "/login/dev",
        data={
            "dev_role": "DEVELOPER",
            "dev_email": cfg["developer"]["email"],
            "dev_password": cfg["developer"]["password"],
        },
        follow_redirects=False,
    ).status_code == 302

    res = c.get("/analytics/deliveries")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Visakhapatnam, Andhra Pradesh" in html
    assert "DEMO-VIZAG-001" in html
    assert "MVP Colony" in html
    assert "Siripuram" in html
    assert "Jagadamba Junction" in html
    assert "Visakhapatnam Railway Station" in html
