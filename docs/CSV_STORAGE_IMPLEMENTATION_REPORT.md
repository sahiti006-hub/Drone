# DroneDispatch – Local CSV Storage Implementation Report

**Project:** Smart Multipurpose Emergency Drone Delivery and Route Optimization System (DroneDispatch)  
**Scope:** Local development ONLY (`STORAGE_BACKEND=csv`, hard-blocked in production and on Vercel)  
**Source Database:** `instance/drone_system.db` (Alembic revision `7c3f198b42e0`, preserved untouched)  
**CSV Data Store:** `data/csv/` (gitignored; existing tracked `data/experiments/` datasets preserved untouched)  
**Date:** December 28, 2026  

---

## 1. Architecture Overview

An initial read-only inspection found **229+ direct SQLAlchemy `db.session.*` / `*.query.*` call sites across 20 modules** (e.g., `simulation_service.py`: 55, `dashboard.py`: 28, `delivery_service.py`: 19, `booking_routes.py`: 18, `payment_service.py`: 16).

Rather than duplicating business logic across 20 modules, CSV storage was implemented using a clean two-layer design:

1. **Reusable CSV Storage Layer — `app/services/csv_storage_service.py`**
   - Pure Python `csv` module, UTF-8 encoding (`newline=""`), derived strictly from SQLAlchemy `db.metadata.sorted_tables` (zero column drift).
   - Required public API: `read_records`, `get_record`, `insert_record`, `update_record`, `delete_record`, `search_records`, `get_next_id` (plus `ensure_table_file` and `write_all_records`).
   - Explicit serialization/deserialization for `Integer`, `Boolean` (`true`/`false`), `Numeric`/`Decimal` (exact scale preserved), `Float`, `DateTime` (ISO-8601 UTC), JSON text columns (validated on read & write), and `NULL` values.
   - Cross-platform exclusive file locking (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) paired with per-file `threading.RLock`.
   - Atomic writes via temporary file in the target directory + `flush()` + `os.fsync()` + `os.replace()`.
   - Explicit exceptions (`CsvFileNotFoundError`, `CsvCorruptedError`, `CsvDuplicateKeyError`, `CsvForeignKeyError`, `CsvValidationError`) — never silently returns empty lists on storage errors.
   - Path confinement against an allowlist of the 21 model table names.

2. **Transparent SQLAlchemy ↔ CSV Bridge — `app/services/csv_sync_bridge.py`**
   - Activates **only** when `STORAGE_BACKEND=csv` outside production and Vercel.
   - Binds SQLAlchemy to an ephemeral in-memory working index (`sqlite:///:memory:` with `StaticPool`) — **zero** connection to `instance/drone_system.db`, Railway MySQL, or PostgreSQL, and **zero** Alembic migrations executed.
   - Loads all 21 CSV files from `data/csv/` on startup in strict topological FK dependency order (fails loudly if any CSV is missing or corrupted).
   - Tracks modified tables via SQLAlchemy `Session` `after_flush` (using `session.get_bind()` for Flask-SQLAlchemy 3.x compatibility) and atomically persists dirty tables back to disk via `CsvStorageService` in `before_commit`.
   - Clears pending state cleanly on `after_commit` / `after_rollback`.
   - All existing auth, RBAC, developer login, booking, drone availability/allocation, universal & two-way delivery, route optimization, live simulation, weather intelligence, dynamic pricing, payments/refunds, notifications, saved locations, delivery ratings, and analytics routes operate seamlessly with zero business-logic duplication.

---

## 2. Tables & Verified Migration Counts

Exported by `scripts/migrate_sqlite_to_csv.py` (read-only `mode=ro` SQLite source, topological FK order).  
`alembic_version` is excluded from CSV files (internal Alembic metadata).  
`migtest@example.com` (`users.id=8`, unhashed leftover test record, **0** FK references) was explicitly excluded.

| Table CSV File | Columns | SQLite Rows | Excluded | Exported CSV Rows |
| :--- | ---: | ---: | ---: | ---: |
| `drones.csv` | 11 | 12 | 0 | 12 |
| `pricing_configurations.csv` | 19 | 1 | 0 | 1 |
| `safe_diversion_locations.csv` | 11 | 3 | 0 | 3 |
| `users.csv` | 7 | 8 | 1 (`migtest@example.com`) | 7 |
| `weather_observations.csv` | 11 | 0 | 0 | 0 |
| `delivery_requests.csv` | 25 | 75 | 0 | 75 |
| `drone_quotes.csv` | 32 | 168 | 0 | 168 |
| `saved_locations.csv` | 9 | 0 | 0 | 0 |
| `drone_bookings.csv` | 23 | 6 | 0 | 6 |
| `routes.csv` | 10 | 234 | 0 | 234 |
| `weather_snapshots.csv` | 9 | 1 | 0 | 1 |
| `delivery_ratings.csv` | 8 | 0 | 0 | 0 |
| `drone_assignments.csv` | 7 | 34 | 0 | 34 |
| `notifications.csv` | 11 | 11 | 0 | 11 |
| `payment_transactions.csv` | 17 | 5 | 0 | 5 |
| `request_activities.csv` | 11 | 8 | 0 | 8 |
| `route_waypoints.csv` | 6 | 770 | 0 | 770 |
| `refund_transactions.csv` | 9 | 0 | 0 | 0 |
| `simulation_runs.csv` | 20 | 29 | 0 | 29 |
| `analysis_logs.csv` | 9 | 23 | 0 | 23 |
| `weather_alerts.csv` | 10 | 0 | 0 | 0 |
| **Total (21 application tables)** | — | **1,388** | **1** | **1,387** |

* **Verification (`--verify-only`):** `[PASS] All 21 CSV tables verified (1387 records, PKs & FKs valid).`
* **Original SQLite integrity:** `instance/drone_system.db` SHA-256 unchanged before and after migration (`b4e827210344eaa22c89861d6d71f77f0907b646f21a42e7553302a2bae82aea`).
* **Migration summary JSON:** `backups/last_csv_migration_summary.json` (gitignored).
* **Password hashes:** Existing `scrypt` hashes preserved verbatim; no plaintext passwords exported.

---

## 3. Files Created & Modified

**Created:**
- `app/services/csv_storage_service.py` — Atomic, file-locked CSV storage service.
- `app/services/csv_sync_bridge.py` — Transparent SQLAlchemy ↔ CSV sync bridge.
- `scripts/migrate_sqlite_to_csv.py` — Read-only SQLite-to-CSV export & verification tool (`--dry-run`, `--execute`, `--verify-only`, `--backup-existing`, `--exclude-user-email`).
- `tests/test_csv_storage.py` — 7 unit/integration tests for CSV storage, migration, persistence across restarts, auth/RBAC/dev login, static URL protection, and production/Vercel blocking.
- `docs/CSV_STORAGE_IMPLEMENTATION_REPORT.md` — This report.

**Modified:**
- `app/config.py` — Added `STORAGE_BACKEND` & `CSV_STORAGE_DIR`; `validate_production_environment()` rejects `STORAGE_BACKEND=csv`.
- `app/__init__.py` — Hard-blocks `STORAGE_BACKEND=csv` in production and on Vercel; initializes ephemeral in-memory index + CSV sync bridge when enabled locally.
- `app/routes/health.py` — Admin-only `/api/health/db` reports `engine_dialect: "csv"` and `database_name: "local-csv-store"` cleanly in CSV mode; public `/api/health` remains minimal.
- `app/routes/dashboard.py` — Developer dashboard displays `csv` dialect and `N/A (CSV local store)` for Alembic revision.
- `.gitignore` — Added `data/csv/` and `backups/` (preserving tracked `data/experiments/`).
- `.env.example` — Added safe `STORAGE_BACKEND` and `CSV_STORAGE_DIR` placeholders.

---

## 4. Security & Final Validation Checks

- **`data/csv/` and `backups/` excluded from Git:** Verified with `git check-ignore -v` (`.gitignore:51` and `.gitignore:52`); `git ls-files data/csv/ backups/` returns empty.
- **CSV files not exposed via static HTTP routes:** Verified `GET /data/csv/users.csv` → `404` and `GET /static/../data/csv/users.csv` → `404`.
- **Production & Vercel hard-block:** `STORAGE_BACKEND=csv` raises `ValueError` inside both `validate_production_environment()` and `create_app("production")` / `VERCEL=1`.
- **Temporary developer login:** Works cleanly in CSV mode and remains hard-blocked in production and on Vercel.
- **Live smoke test against migrated `data/csv/`:**
  - Loaded `7` users (`migtest@example.com` absent), `12` drones, `75` requests, `234` routes, `770` waypoints, `6` bookings, `34` assignments, `5` payments, `11` notifications, `29` simulation runs.
  - `GET /login` → `200`, `GET /api/health` → `200 healthy`, `GET /data/csv/users.csv` → `404`.
- **Full automated test suite (`pytest`):**
  ```text
  collected 224 items
  ======================= 223 passed, 1 skipped in 45.90s =======================
  ```
  * All `7/7` new tests in `tests/test_csv_storage.py` passed.
  * Skipped (1): `test_postgres_production_app_boot` (pre-existing local `psycopg` download timeout from `files.pythonhosted.org`).
  * Zero existing tests deleted or weakened.

---

## 5. How to Run Locally with CSV Storage

```powershell
$env:FLASK_ENV = "development"
$env:STORAGE_BACKEND = "csv"
$env:CSV_STORAGE_DIR = "data/csv"
.\.venv\Scripts\python.exe run.py
```

To switch back to the existing SQLite fallback, unset `$env:STORAGE_BACKEND` (or set it to `sqlalchemy`).

To re-export from SQLite (creates a timestamped backup under `backups/` first):
```powershell
.\.venv\Scripts\python.exe scripts\migrate_sqlite_to_csv.py --execute --backup-existing
```

---

## 6. Limitations & Remaining Notes

1. **Local single-process development only:** The in-memory working index lives inside one Flask process. Running multiple Gunicorn workers or serverless functions would cause processes to diverge in memory; never use CSV storage in production or Vercel (already blocked in code).
2. **External edits to CSV files while server is running:** Changes edited directly in Excel while Flask is running are loaded on server restart, not hot-reloaded into memory.
3. **Spreadsheet `NULL` representation:** Empty CSV cells (`""`) deserialize to `None` (`NULL`) for readability in Excel/Calc; empty string vs `NULL` is not distinguished separately on nullable text columns.
4. **Full-table rewrite on commit:** Dirty tables are rewritten atomically on `db.session.commit()`, which is very fast for thousands of rows in local development but not meant for large-scale workloads.
5. **Uncommitted Git state:** No commits, pushes, or Vercel deployments were performed.
