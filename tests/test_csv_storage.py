"""Comprehensive tests for Local-Only CSV Storage Layer, Migration Utility, and Flask Integration."""

import concurrent.futures
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app import create_app
from app.config import ProductionConfig, validate_production_environment
from app.extensions import db
from app.models.delivery_request import DeliveryRequest, EmergencyType, RequestPriority, RequestStatus
from app.models.drone import Drone, DroneStatus
from app.models.user import User, UserRole
from app.services.csv_storage_service import (
    CsvCorruptedError,
    CsvDuplicateKeyError,
    CsvFileNotFoundError,
    CsvForeignKeyError,
    CsvStorageService,
    CsvValidationError,
)


@pytest.fixture()
def csv_service(app, tmp_path):
    """Provide an isolated CsvStorageService backed by project SQLAlchemy metadata."""
    csv_dir = tmp_path / "csv_store"
    svc = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)
    for name in svc.table_names:
        svc.ensure_table_file(name)
    return svc


def _sample_user(uid=None, email="alice@example.org", role="REQUESTER"):
    rec = {
        "full_name": "Alice Test",
        "email": email,
        "password_hash": "scrypt:32768:8:1$salt$hash",
        "role": role,
        "is_active": True,
        "created_at": datetime(2026, 12, 1, 10, 30, 0),
    }
    if uid is not None:
        rec["id"] = uid
    return rec


def _sample_drone(did=None, code="DRN-CSV-01"):
    rec = {
        "drone_code": code,
        "model_name": "AeroCSV X1",
        "maximum_payload_kg": Decimal("5.50"),
        "battery_capacity_wh": Decimal("600.00"),
        "current_battery_wh": Decimal("580.25"),
        "cruise_speed_kmh": Decimal("55.00"),
        "status": DroneStatus.AVAILABLE.value,
        "is_decommissioned": False,
        "created_at": datetime(2026, 12, 1, 10, 0, 0),
        "updated_at": datetime(2026, 12, 1, 10, 0, 0),
    }
    if did is not None:
        rec["id"] = did
    return rec


def test_csv_crud_roundtrip_and_type_preservation(csv_service):
    """Verify insert, read, get, search, update, delete, get_next_id and strict type fidelity."""
    assert csv_service.get_next_id("users") == 1
    assert csv_service.read_records("users") == []

    u = csv_service.insert_record("users", _sample_user())
    assert u["id"] == 1
    assert csv_service.get_next_id("users") == 2

    fetched = csv_service.get_record("users", 1)
    assert fetched["email"] == "alice@example.org"
    assert fetched["password_hash"] == "scrypt:32768:8:1$salt$hash"
    assert fetched["is_active"] is True
    assert isinstance(fetched["created_at"], datetime)

    # Decimal preservation on drones
    d = csv_service.insert_record("drones", _sample_drone())
    assert d["current_battery_wh"] == Decimal("580.25")
    assert isinstance(d["current_battery_wh"], Decimal)

    # Search
    matches = csv_service.search_records("users", {"email": "alice@example.org", "is_active": True})
    assert len(matches) == 1
    assert csv_service.search_records("users", {"email": "missing@example.org"}) == []

    # Update
    updated = csv_service.update_record("users", 1, {"full_name": "Alice Updated", "is_active": False})
    assert updated["full_name"] == "Alice Updated"
    assert updated["is_active"] is False

    # Delete
    assert csv_service.delete_record("users", 1) is True
    assert csv_service.delete_record("users", 1) is False
    assert csv_service.get_record("users", 1) is None


def test_csv_duplicate_pk_and_foreign_key_validation(csv_service):
    """Duplicate primary keys and missing foreign keys must raise explicit errors."""
    csv_service.insert_record("users", _sample_user(uid=10))

    with pytest.raises(CsvDuplicateKeyError):
        csv_service.insert_record("users", _sample_user(uid=10, email="bob@example.org"))

    # Missing requester_id foreign key
    bad_req = {
        "requester_id": 999,
        "emergency_type": EmergencyType.BLOOD_SUPPLY.value,
        "pickup_latitude": Decimal("12.9716000"),
        "pickup_longitude": Decimal("77.5946000"),
        "destination_latitude": Decimal("12.9352000"),
        "destination_longitude": Decimal("77.6245000"),
        "payload_weight_kg": Decimal("1.50"),
        "priority": RequestPriority.HIGH.value,
        "status": RequestStatus.PENDING.value,
        "delivery_direction": "SEND",
        "created_at": datetime(2026, 12, 1, 11, 0, 0),
        "updated_at": datetime(2026, 12, 1, 11, 0, 0),
    }
    with pytest.raises(CsvForeignKeyError):
        csv_service.insert_record("delivery_requests", bad_req)

    # Valid FK insert succeeds
    bad_req["requester_id"] = 10
    inserted = csv_service.insert_record("delivery_requests", bad_req)
    assert inserted["id"] == 1

    # Deleting referenced parent user is blocked
    with pytest.raises(CsvForeignKeyError):
        csv_service.delete_record("users", 10)


def test_csv_missing_and_corrupted_file_handling(csv_service):
    """Missing or corrupted CSV files must raise loudly instead of returning empty records."""
    users_path = csv_service.base_dir / "users.csv"
    users_path.unlink()
    with pytest.raises(CsvFileNotFoundError):
        csv_service.read_records("users")

    # Wrong header
    users_path.write_text("bad,header,only\n1,2,3\n", encoding="utf-8")
    with pytest.raises(CsvCorruptedError, match="header mismatch"):
        csv_service.read_records("users")

    # Empty file (missing header)
    users_path.write_text("", encoding="utf-8")
    with pytest.raises(CsvCorruptedError, match="completely empty"):
        csv_service.read_records("users")

    # Corrupted integer value
    drones_path = csv_service.base_dir / "drones.csv"
    cols = [c.name for c in csv_service._get_table("drones").columns]
    bad_vals = ["not-an-int"] + [""] * (len(cols) - 1)
    drones_path.write_text(",".join(cols) + "\n" + ",".join(bad_vals) + "\n", encoding="utf-8")
    with pytest.raises(CsvCorruptedError):
        csv_service.read_records("drones")

    # Invalid JSON column validation on insert
    with pytest.raises(CsvValidationError, match="JSON"):
        csv_service.insert_record("simulation_runs", {
            "run_code": "SIM-BAD",
            "parameters_json": "{not valid json",
            "status": "CREATED",
            "current_progress_percent": 0.0,
            "elapsed_sim_seconds": 0.0,
            "total_sim_seconds": 0.0,
            "distance_covered_km": 0.0,
            "remaining_distance_km": 0.0,
            "speed_multiplier": 1.0,
            "created_at": datetime(2026, 12, 1, 12, 0, 0),
        })


def test_csv_concurrent_writes_preserve_all_records(csv_service):
    """Concurrent multi-threaded inserts must serialize cleanly without losing records."""
    def worker(idx: int):
        return csv_service.insert_record("users", _sample_user(email=f"user{idx}@concurrent.test"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(24)))

    assert len(results) == 24
    all_users = csv_service.read_records("users")
    assert len(all_users) == 24
    assert len({r["id"] for r in all_users}) == 24


def test_sqlite_to_csv_migration_script_and_backup_guard(tmp_path):
    """Migration script runs dry-run, exports cleanly, excludes migtest@example.com, and requires backup before overwrite."""
    script = Path(__file__).resolve().parent.parent / "scripts" / "migrate_sqlite_to_csv.py"
    src_db = Path(__file__).resolve().parent.parent / "instance" / "drone_system.db"
    if not src_db.exists():
        pytest.skip("Local instance/drone_system.db not present")

    out_dir = tmp_path / "csv_out"
    backup_dir = tmp_path / "backups"

    # Dry-run writes nothing
    r_dry = subprocess.run(
        [sys.executable, str(script), "--sqlite-path", str(src_db), "--csv-dir", str(out_dir), "--backup-dir", str(backup_dir), "--dry-run"],
        capture_output=True, text=True,
    )
    assert r_dry.returncode == 0, r_dry.stderr + r_dry.stdout
    assert "1387 CSV rows" in (r_dry.stdout + r_dry.stderr)
    assert not out_dir.exists()

    # Execute export
    r_exec = subprocess.run(
        [sys.executable, str(script), "--sqlite-path", str(src_db), "--csv-dir", str(out_dir), "--backup-dir", str(backup_dir), "--execute"],
        capture_output=True, text=True,
    )
    assert r_exec.returncode == 0, r_exec.stderr + r_exec.stdout
    assert (out_dir / "users.csv").exists()
    assert not (out_dir / "alembic_version.csv").exists()
    assert "migtest@example.com" not in (out_dir / "users.csv").read_text(encoding="utf-8")

    # Re-running without --backup-existing refuses overwrite
    r_refuse = subprocess.run(
        [sys.executable, str(script), "--sqlite-path", str(src_db), "--csv-dir", str(out_dir), "--backup-dir", str(backup_dir), "--execute"],
        capture_output=True, text=True,
    )
    assert r_refuse.returncode != 0

    # Re-running with --backup-existing creates timestamped backup first
    r_bak = subprocess.run(
        [sys.executable, str(script), "--sqlite-path", str(src_db), "--csv-dir", str(out_dir), "--backup-dir", str(backup_dir), "--execute", "--backup-existing"],
        capture_output=True, text=True,
    )
    assert r_bak.returncode == 0, r_bak.stderr + r_bak.stdout
    assert list(backup_dir.glob("csv_backup_*"))


def test_csv_backend_rejected_in_production_and_vercel(monkeypatch):
    """STORAGE_BACKEND=csv must fail closed in production mode and on Vercel."""
    monkeypatch.setenv("STORAGE_BACKEND", "csv")
    monkeypatch.setenv("SECRET_KEY", "c7b508f77395b2c7e09ab43e74a62e08df079b76c703b44b82d3e0df7ac4435b")
    monkeypatch.setenv("DATABASE_URL", "mysql+pymysql://u:p@db.remote.example.com:3306/dronedb")

    with pytest.raises(ValueError, match="STORAGE_BACKEND=csv is prohibited in production"):
        validate_production_environment(ProductionConfig)

    with pytest.raises(ValueError, match="STORAGE_BACKEND=csv is strictly prohibited"):
        create_app("production")

    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(ValueError, match="STORAGE_BACKEND=csv is strictly prohibited"):
        create_app("development")


def test_flask_app_csv_backend_full_persistence_auth_rbac_and_static_security(monkeypatch, tmp_path, app):
    """Full Flask app on STORAGE_BACKEND=csv persists writes to CSV, enforces auth/RBAC/dev login, and never exposes CSVs statically."""
    csv_dir = tmp_path / "app_csv"
    svc = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)
    for name in svc.table_names:
        svc.ensure_table_file(name)

    # Seed one real requester and one real admin into CSV
    req_user = User("CSV Requester", "csvreq@example.org", "CsvReqPass2026!", UserRole.REQUESTER.value)
    adm_user = User("CSV Admin", "csvadmin@example.org", "CsvAdmPass2026!", UserRole.ADMIN.value)
    svc.insert_record("users", {
        "id": 1, "full_name": req_user.full_name, "email": req_user.email,
        "password_hash": req_user.password_hash, "role": req_user.role, "is_active": True,
        "created_at": datetime(2026, 12, 1, 9, 0, 0),
    })
    svc.insert_record("users", {
        "id": 2, "full_name": adm_user.full_name, "email": adm_user.email,
        "password_hash": adm_user.password_hash, "role": adm_user.role, "is_active": True,
        "created_at": datetime(2026, 12, 1, 9, 0, 0),
    })
    svc.insert_record("drones", _sample_drone(did=1, code="DRN-LIVE-CSV"))

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("STORAGE_BACKEND", "csv")
    monkeypatch.setenv("CSV_STORAGE_DIR", str(csv_dir))
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_EMAIL", "csvdev@local.invalid")
    monkeypatch.setenv("DEV_LOGIN_DEVELOPER_PASSWORD", "TempCsvDev2026!")

    csv_app = create_app("development")
    csv_app.config["WTF_CSRF_ENABLED"] = False
    c = csv_app.test_client()

    # CSV files are never served via HTTP static paths
    assert c.get("/data/csv/users.csv").status_code == 404
    assert c.get("/static/../data/csv/users.csv").status_code == 404

    # Public health check minimal; returns 200
    health = c.get("/api/health")
    assert health.status_code == 200
    assert "database" not in health.get_json()

    # Real CSV-backed user login works & RBAC blocks admin dashboard
    login_r = c.post("/login", data={"email": "csvreq@example.org", "password": "CsvReqPass2026!"}, follow_redirects=False)
    assert login_r.status_code == 302
    assert c.get("/requester/dashboard").status_code == 200
    assert c.get("/admin/dashboard").status_code == 403

    # Create a delivery request via app route -> persisted to CSV file
    create_r = c.post("/requester/requests", data={
        "emergency_type": EmergencyType.BLOOD_SUPPLY.value,
        "priority": RequestPriority.HIGH.value,
        "pickup_latitude": "12.9716",
        "pickup_longitude": "77.5946",
        "destination_latitude": "12.9352",
        "destination_longitude": "77.6245",
        "payload_weight_kg": "1.2",
        "description": "CSV Persistence Test",
    }, follow_redirects=False)
    assert create_r.status_code == 302

    # Verify directly in CSV file on disk
    persisted = svc.read_records("delivery_requests")
    assert len(persisted) == 1
    assert persisted[0]["description"] == "CSV Persistence Test"

    # Restart a fresh Flask app instance pointing to same CSV dir -> data survives restart!
    csv_app2 = create_app("development")
    csv_app2.config["WTF_CSRF_ENABLED"] = False
    c2 = csv_app2.test_client()

    # Admin login verifies health/db reports 'csv' dialect cleanly
    adm_r = c2.post("/login", data={"email": "csvadmin@example.org", "password": "CsvAdmPass2026!"}, follow_redirects=False)
    assert adm_r.status_code == 302
    diag = c2.get("/api/health/db").get_json()["diagnostics"]
    assert diag["engine_dialect"] == "csv"
    assert diag["user_count"] == 2

    # Delivery request persisted across restart
    req_list_html = c2.get("/requests").get_data(as_text=True)
    assert "CSV Persistence Test" in req_list_html or "BLOOD_SUPPLY" in req_list_html

    # Dev login also still works in CSV mode
    c2.post("/logout")
    dev_r = c2.post(
        "/login/dev",
        data={
            "dev_role": "DEVELOPER",
            "dev_email": "csvdev@local.invalid",
            "dev_password": "TempCsvDev2026!",
        },
        follow_redirects=False,
    )
    assert dev_r.status_code == 302
    dev_dash = c2.get("/developer/dashboard")
    assert dev_dash.status_code == 200
    assert "N/A (CSV local store)" in dev_dash.get_data(as_text=True)
