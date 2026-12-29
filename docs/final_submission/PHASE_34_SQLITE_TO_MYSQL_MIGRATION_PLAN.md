# PHASE 34 – SQLITE TO RAILWAY MYSQL DATA MIGRATION PLAN

**Project:** Smart Multipurpose Emergency Drone Delivery and Route Optimization System (DroneDispatch)  
**Source Database:** `instance/drone_system.db` (SQLite, read-only inspected)  
**Target Database:** Railway-hosted MySQL (InnoDB, `utf8mb4`, currently empty)  
**Alembic Revision:** `7c3f198b42e0` (head — single linear chain of 7 revisions)  
**Migration Script:** `scripts/migrate_sqlite_to_mysql.py` (default `--dry-run`, never executed yet)  
**Plan Date:** December 28, 2026  
**Execution Status:** **PREPARED ONLY — NOT EXECUTED** (no database modified, no migration run, no Git commit/push)

---

## 1. Source Database & Schema Audit Summary

Read-only inspection (`mode=ro`) of `instance/drone_system.db` (`598,016` bytes) confirmed:

* **Total tables:** **22** (`21` SQLAlchemy model tables + `alembic_version`)
* **Total records:** **1,389** (`1,388` application rows + `1` `alembic_version` row)
* **Model ↔ SQLite schema drift:** **0 tables missing, 0 columns missing, 0 extra columns**
* **Foreign-key integrity (`PRAGMA foreign_key_check`):** **0 violations**
* **Circular foreign-key dependencies:** **NONE** (strict Directed Acyclic Graph — `FOREIGN_KEY_CHECKS=1` can stay **enabled** throughout the entire transfer!)
* **VARCHAR length overflow:** **0 violations**
* **JSON validity (`*_json` columns):** **0 invalid JSON rows**
* **Boolean values (`0`/`1` only):** **0 invalid rows**
* **Numeric precision/scale range:** **0 overflow rows**
* **NOT NULL constraint violations:** **0 violations**
* **Case-insensitive unique-key collisions (MySQL `utf8mb4_0900_ai_ci`):** **0 collisions** across all 11 unique string columns
* **4-byte UTF-8 (emoji) characters in current data:** **None** (still use `utf8mb4` on MySQL for future safety)
* **`alembic_version` value:** `'7c3f198b42e0'` (length 12, fits `VARCHAR(32)`)

### Exact Topological Insertion Order & Row Counts

| Order | Table | Rows | Max `id` | Foreign Keys (Parent Table, `ON DELETE`) |
| :---: | :--- | ---: | ---: | :--- |
| 1 | `drones` | 12 | 12 | *(none)* |
| 2 | `pricing_configurations` | 1 | 1 | *(none)* |
| 3 | `safe_diversion_locations` | 3 | 3 | *(none)* |
| 4 | `users` | 8 | 8 | *(none)* |
| 5 | `weather_observations` | 0 | — | *(none)* |
| 6 | `delivery_requests` | 75 | 75 | `users.id` (`RESTRICT`) |
| 7 | `drone_quotes` | 168 | 168 | `pricing_configurations.id` (`SET NULL`), `drones.id` (`RESTRICT`), `users.id` (`RESTRICT`) |
| 8 | `saved_locations` | 0 | — | `users.id` (`CASCADE`) |
| 9 | `drone_bookings` | 6 | 6 | `drone_quotes.id` (`RESTRICT`), `drones.id` (`RESTRICT`), `users.id` (`RESTRICT`), `delivery_requests.id` (`SET NULL`) |
| 10 | `routes` | 234 | 234 | `delivery_requests.id` (`CASCADE`) |
| 11 | `weather_snapshots` | 1 | 1 | `delivery_requests.id` (`SET NULL`) |
| 12 | `delivery_ratings` | 0 | — | `users.id` (`CASCADE`), `drone_bookings.id` (`CASCADE`) |
| 13 | `drone_assignments` | 34 | 34 | `routes.id` (`RESTRICT`), `drones.id` (`RESTRICT`), `delivery_requests.id` (`RESTRICT`) |
| 14 | `notifications` | 11 | 11 | `users.id` (`CASCADE`), `drone_bookings.id` (`CASCADE`), `delivery_requests.id` (`SET NULL`) |
| 15 | `payment_transactions` | 5 | 5 | `delivery_requests.id` (`SET NULL`), `users.id` (`RESTRICT`), `drone_bookings.id` (`RESTRICT`) |
| 16 | `request_activities` | 8 | 8 | `delivery_requests.id` (`CASCADE`), `users.id` (`SET NULL`), `drone_bookings.id` (`SET NULL`) |
| 17 | `route_waypoints` | 770 | 770 | `routes.id` (`CASCADE`) |
| 18 | `refund_transactions` | 0 | — | `payment_transactions.id` (`RESTRICT`), `drone_bookings.id` (`RESTRICT`) |
| 19 | `simulation_runs` | 29 | 29 | `drone_assignments.id` (`SET NULL`) |
| 20 | `analysis_logs` | 23 | 23 | `simulation_runs.id` (`SET NULL`) |
| 21 | `weather_alerts` | 0 | — | `simulation_runs.id` (`CASCADE`), `drone_bookings.id` (`CASCADE`) |
| — | `alembic_version` | 1 | — | *(managed solely by `flask db upgrade`, NOT copied by data script)* |
| **Total** | **22 tables** | **1,389** | — | **Strict DAG (0 circular FKs)** |

### Existing `users` Table Audit (Emails & Hash Algorithm Only — No Hashes Printed)

| `id` | Role | Active | Hash Algorithm | Email | Notes |
| :---: | :--- | :---: | :--- | :--- | :--- |
| 1 | `ADMIN` | 1 | `scrypt` | `admin@emergencydrone.org` | Valid scrypt hash |
| 2 | `OPERATOR` | 1 | `scrypt` | `operator@emergencydrone.org` | Valid scrypt hash |
| 3 | `REQUESTER` | 1 | `scrypt` | `requester@hospital.org` | Valid scrypt hash |
| 4 | `ADMIN` | 1 | `scrypt` | `superadmin@emergencydrone.org` | Valid scrypt hash |
| 5 | `ADMIN` | 1 | `scrypt` | `admin@dispatch.org` | Valid scrypt hash |
| 6 | `OPERATOR` | 1 | `scrypt` | `operator@dispatch.org` | Valid scrypt hash |
| 7 | `REQUESTER` | 1 | `scrypt` | `doctor@hospital.org` | Valid scrypt hash |
| 8 | `REQUESTER` | 1 | **UNHASHED/INVALID** | `migtest@example.com` | **Leftover test row; 0 FK references** |

> **Operator decision required for `users.id=8` (`migtest@example.com`):**  
> By default, the migration script preserves **all 8 users (1,389 total records)** verbatim without silently skipping anything. If you prefer to omit this leftover test record during transfer, pass `--exclude-user-email migtest@example.com` explicitly (the script verifies it has zero FK references before excluding it).

---

## 2. MySQL Compatibility Audit of All 7 Alembic Migrations

Offline MySQL DDL compilation was run across the entire migration chain:
`d0eddf8e4e58 → ab0875cf4242 → 0deb501a097c → 39a06143601a → d1cf5dcd02eb → 6a2d81e9b161 → 7c3f198b42e0`

| Finding | Location | Severity | Details & Action |
| :--- | :--- | :---: | :--- |
| **Expression `DEFAULT (0.0)` / `DEFAULT (1.0)` on `FLOAT`** | `0deb501a097c` lines 23, 27–30, 32 | **MEDIUM** | Compiles to `ALTER TABLE simulation_runs ADD COLUMN ... FLOAT NOT NULL DEFAULT (0.0)`. **Supported on MySQL 8.0.13+** (Railway MySQL 8.x/9.x supports it). Fails with syntax error `1064` on MySQL 5.7 or older MariaDB. Confirm Railway MySQL version is `>= 8.0.13` before running `flask db upgrade`. |
| **`DateTime(timezone=True)` maps to naive `DATETIME`** | All model timestamp columns | **LOW** | MySQL `DATETIME` stores UTC values without timezone offset and truncates/rounds fractional microseconds. Only 1 column in current SQLite data (`users.created_at`) contains microseconds. The migration script converts ISO-8601 values to UTC-naive `datetime` and allows `< 1s` rounding tolerance during verification. |
| **String-quoted `DEFAULT '1'` on `INTEGER`** | `7c3f198b42e0` line 48 (`delivery_requests.package_count`) | **LOW** | Compiles to `INTEGER DEFAULT '1'`. Valid in MySQL 8.0+ (implicitly coerced to integer `1`). Do not rewrite applied migration history unless needed. |
| **All `op.batch_alter_table(...)` blocks** | All 7 migrations | **OK** | On MySQL, Alembic emits native `ALTER TABLE` / `CREATE INDEX` statements (table-copy mode is SQLite-only). All foreign keys and unique constraints have explicit names compatible with InnoDB. |
| **`VARCHAR` & index key length limits (`utf8mb4`)** | All models & indexes | **OK** | Every `String` specifies an explicit length; zero indexed columns exceed MySQL's 3,072-byte `utf8mb4` InnoDB limit (or even the legacy 767-byte limit). |
| **PyMySQL `ssl-mode=REQUIRED` incompatibility** | Railway / Aiven URI query params | **IMPORTANT** | `PyMySQL` rejects `ssl-mode` with `TypeError`. Use `mysql+pymysql://.../?charset=utf8mb4` (or `?ssl_verify_cert=true` if SSL verification is required). `scripts/migrate_sqlite_to_mysql.py` explicitly rejects `ssl-mode`. |
| **`db.get_engine()` deprecation warning** | `migrations/env.py` line 21 | **LOW** | Falls back cleanly to `.engine` on Flask-SQLAlchemy 3.1.1; harmless for `flask db upgrade`. |

---

## 3. Data Migration Utility Design (`scripts/migrate_sqlite_to_mysql.py`)

Key engineering protections built into the script:

1. **Read-only source preservation:** Opens `instance/drone_system.db` via `file:<path>?mode=ro` (`uri=True`) and logs its SHA-256 checksum **before and after** execution.
2. **Dry-run default:** Running without mode flags defaults to `--dry-run` (zero writes to either database).
3. **No schema DDL / no `db.create_all()`:** Refuses to run unless Railway MySQL already has all 21 tables and `alembic_version = '7c3f198b42e0'`.
4. **No hardcoded secrets:** Reads target credentials solely from `DATABASE_URL` env var; masks all printed URLs (`mysql+pymysql://***:***@host:port/db`); never logs passwords or password hashes.
5. **Conflict-safe & restart-safe:**
   * **`--execute` (initial transfer):** Aborts immediately if **any** target table contains rows. Runs all inserts inside a **single InnoDB transaction** with `FOREIGN_KEY_CHECKS=1`.
   * **`--resume` (recovery after interruption):** Inserts only missing primary keys, compares **every column** of every existing row byte-for-value (`Decimal`, `bool`, JSON, `password_hash`, `NULL`, and UTC `DATETIME`), and aborts + rolls back immediately on ANY mismatch or unexpected extra target row.
6. **Sequence integrity:** After committing, raises `AUTO_INCREMENT = MAX(id) + 1` on every non-empty table so new bookings/users never collide with migrated IDs.
7. **Full post-migration verification (`--verify-only`):** Validates `alembic_version`, per-table row counts, exact PK ID sets, every column value, `Decimal` column sums, and MySQL FK orphan counts.

---

## 4. Exact Migration Commands (Do NOT Execute Until Approved)

### Step 1 — Create a Local Backup Copy of SQLite (Safety Snapshot)
```powershell
Copy-Item instance\drone_system.db instance\drone_system.backup_pre_mysql.db
```

### Step 2 — Configure Railway MySQL Variables in PowerShell (Current Session Only)
```powershell
$env:FLASK_ENV = "production"
$env:SECRET_KEY = "<YOUR_HIGH_ENTROPY_SECRET_KEY_MIN_32_CHARS>"
# Replace mysql:// with mysql+pymysql:// if needed; do NOT include ssl-mode=REQUIRED
$env:DATABASE_URL = "mysql+pymysql://<USER>:<PASSWORD>@<RAILWAY_HOST>:<PORT>/<DB_NAME>?charset=utf8mb4"
```

### Step 3 — Confirm Railway MySQL Is Empty & Version `>= 8.0.13`
```powershell
.\.venv\Scripts\python.exe -c "
import os, sqlalchemy as sa
e = sa.create_engine(os.environ['DATABASE_URL'])
with e.connect() as c:
    print('MySQL version:', c.execute(sa.text('SELECT VERSION()')).scalar())
    print('Existing tables:', sa.inspect(c).get_table_names())
"
```

### Step 4 — Apply Schema via Alembic (Never `db.create_all()`)
```powershell
.\.venv\Scripts\flask.exe db upgrade
.\.venv\Scripts\flask.exe db current   # Expect: 7c3f198b42e0 (head)
```

### Step 5 — Run Data Migration Dry-Run (Zero Writes)
```powershell
.\.venv\Scripts\python.exe scripts\migrate_sqlite_to_mysql.py --dry-run
```

### Step 6 — Execute Data Migration (Atomic InnoDB Transaction)
```powershell
# Transfers ALL 1,388 application rows verbatim (1,389 total including alembic_version):
.\.venv\Scripts\python.exe scripts\migrate_sqlite_to_mysql.py --execute

# Optional: exclude unreferenced leftover test user migtest@example.com:
# .\.venv\Scripts\python.exe scripts\migrate_sqlite_to_mysql.py --execute --exclude-user-email migtest@example.com
```
*(If interrupted midway due to network drop, safely resume without duplicating rows using `--resume`.)*

### Step 7 — Standalone Re-Verification
```powershell
.\.venv\Scripts\python.exe scripts\migrate_sqlite_to_mysql.py --verify-only
```

---

## 5. Rollback & Recovery Procedures

1. **Before Step 6 commits (or on any error during `--execute` / `--resume`):**
   * All inserts execute inside a single InnoDB transaction (`mysql_engine.begin()`). Any exception triggers an automatic `ROLLBACK`, leaving Railway MySQL untouched with zero partial rows.
   * `instance/drone_system.db` is opened strictly read-only (`mode=ro`) and verified via SHA-256 checksum — it cannot be altered or corrupted.
2. **If Step 6 commits partially on an interrupted `--resume` run or fails verification:**
   * Keep the application pointing to SQLite (or wait before switching Vercel `DATABASE_URL`).
   * Inspect which table failed in the verification output.
   * Re-run with `--resume` to finish any missing rows safely, **or** if you need a clean restart on the brand-new Railway database (only while it holds zero live production traffic), restore from a Railway backup / snapshot rather than running destructive commands against live data.
3. **If application behavior issues appear after switching Vercel to Railway MySQL:**
   * Revert `DATABASE_URL` in Vercel only if an alternate database holds current writes; never point Vercel back to local SQLite.
   * Always export a `mysqldump` snapshot of Railway MySQL after Step 7 succeeds and before opening the deployment to users.
