#!/usr/bin/env python3
"""Read-Only SQLite to Local CSV Migration Utility for DroneDispatch.

Guarantees:
- Opens source SQLite strictly in read-only URI mode (mode=ro) and checks SHA-256 before/after.
- Exports all 21 SQLAlchemy application tables in strict topological FK order.
- Excludes Alembic's internal `alembic_version` table from application CSV files.
- Excludes specified test user(s) (e.g., migtest@example.com) ONLY after verifying 0 FK references.
- Preserves exact primary keys, foreign keys, scrypt password hashes, JSON, timestamps,
  Decimal values, booleans, and NULL values.
- Never overwrites an existing CSV export unless --backup-existing is supplied (creates a
  timestamped backup under backups/csv_backup_<timestamp>/ first).
- Verifies per-table row counts, PK uniqueness, and FK consistency after export.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.services.csv_storage_service import CsvStorageService

DEFAULT_SQLITE_PATH = BASE_DIR / "instance" / "drone_system.db"
DEFAULT_CSV_DIR = BASE_DIR / "data" / "csv"
DEFAULT_BACKUP_ROOT = BASE_DIR / "backups"
DEFAULT_EXCLUDED_EMAILS = ["migtest@example.com"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("sqlite_to_csv_migration")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_metadata():
    from app import create_app
    from app.extensions import db

    flask_app = create_app("testing")
    with flask_app.app_context():
        return db.metadata, list(db.metadata.sorted_tables)


def open_sqlite_readonly(sqlite_path: Path) -> sqlite3.Connection:
    if not sqlite_path.exists():
        raise FileNotFoundError(f"Source SQLite database not found: {sqlite_path}")
    conn = sqlite3.connect(f"file:{sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_excluded_users_unreferenced(sq_conn: sqlite3.Connection, tables, exclude_emails: set[str]) -> list[int]:
    if not exclude_emails:
        return []
    placeholders = ", ".join("?" for _ in exclude_emails)
    excluded_ids = [
        r[0]
        for r in sq_conn.execute(
            f'SELECT id FROM "users" WHERE LOWER(email) IN ({placeholders})',
            tuple(sorted(exclude_emails)),
        ).fetchall()
    ]
    if not excluded_ids:
        return []
    id_placeholders = ", ".join("?" for _ in excluded_ids)
    for t in tables:
        for fk in t.foreign_keys:
            if fk.column.table.name == "users" and fk.column.name == "id":
                cnt = sq_conn.execute(
                    f'SELECT COUNT(*) FROM "{t.name}" WHERE "{fk.parent.name}" IN ({id_placeholders})',
                    tuple(excluded_ids),
                ).fetchone()[0]
                if cnt > 0:
                    raise RuntimeError(
                        f"Cannot exclude user ID(s) {excluded_ids}: referenced by {cnt} row(s) in '{t.name}.{fk.parent.name}'."
                    )
    return excluded_ids


def backup_existing_csv_dir(csv_dir: Path, backup_root: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = backup_root / f"csv_backup_{stamp}"
    dest.mkdir(parents=True, exist_ok=True)
    for csv_file in csv_dir.glob("*.csv"):
        shutil.copy2(csv_file, dest / csv_file.name)
    logger.info("Backed up existing CSV files to: %s", dest)
    return dest


def export_table_rows(sq_conn: sqlite3.Connection, table, exclude_emails: set[str]) -> tuple[list[dict[str, Any]], int]:
    cols = [c.name for c in table.columns]
    quoted = ", ".join(f'"{c}"' for c in cols)
    pk_col = [c.name for c in table.primary_key.columns][0]
    raw_rows = sq_conn.execute(f'SELECT {quoted} FROM "{table.name}" ORDER BY "{pk_col}" ASC').fetchall()
    rows: list[dict[str, Any]] = []
    excluded = 0
    for r in raw_rows:
        d = {c: r[c] for c in cols}
        if table.name == "users" and exclude_emails:
            email_val = (d.get("email") or "").strip().lower()
            if email_val in exclude_emails:
                excluded += 1
                logger.info("Excluding user '%s' (id=%s) from CSV export.", email_val, d.get("id"))
                continue
        rows.append(d)
    return rows, excluded


def verify_csv_export(
    storage: CsvStorageService,
    expected_counts: dict[str, int],
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    loaded_pks: dict[str, dict[str, set[Any]]] = {}

    for table in storage.sorted_tables:
        try:
            records = storage.read_records(table.name)
        except Exception as exc:
            errors.append(f"{table.name}: failed read verification ({exc})")
            continue

        expected = expected_counts[table.name]
        if len(records) != expected:
            errors.append(f"{table.name}: count mismatch (expected={expected}, csv={len(records)})")

        pk_col = [c.name for c in table.primary_key.columns][0]
        pk_set = {r[pk_col] for r in records}
        if len(pk_set) != len(records):
            errors.append(f"{table.name}: duplicate primary keys detected.")
        loaded_pks.setdefault(table.name, {})[pk_col] = pk_set

    # Verify foreign-key integrity across all exported CSV files
    for table in storage.sorted_tables:
        records = storage.read_records(table.name)
        for fk in table.foreign_keys:
            parent_tbl = fk.column.table.name
            parent_col = fk.column.name
            valid_parents = loaded_pks.get(parent_tbl, {}).get(parent_col, set())
            for r in records:
                val = r.get(fk.parent.name)
                if val is not None and val not in valid_parents:
                    errors.append(
                        f"{table.name}.{fk.parent.name}={val} references missing {parent_tbl}.{parent_col}"
                    )
                    break

    return len(errors) == 0, errors


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safe SQLite-to-CSV migration utility for DroneDispatch.")
    parser.add_argument("--sqlite-path", type=Path, default=DEFAULT_SQLITE_PATH)
    parser.add_argument("--csv-dir", type=Path, default=DEFAULT_CSV_DIR)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect and report without writing CSV files (default).")
    mode.add_argument("--execute", action="store_true", help="Export all application tables to CSV files.")
    mode.add_argument("--verify-only", action="store_true", help="Verify existing CSV files against SQLite source.")
    parser.add_argument("--backup-existing", action="store_true", help="Backup existing CSV files before overwriting.")
    parser.add_argument(
        "--exclude-user-email",
        action="append",
        default=None,
        help="User email(s) to exclude (default: migtest@example.com). Pass empty string to exclude none.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    is_dry_run = not (args.execute or args.verify_only)
    raw_excludes = DEFAULT_EXCLUDED_EMAILS if args.exclude_user_email is None else args.exclude_user_email
    exclude_emails = {e.strip().lower() for e in raw_excludes if e.strip()}

    sqlite_path = args.sqlite_path.resolve()
    csv_dir = args.csv_dir.resolve()
    logger.info("Mode: %s", "DRY-RUN" if is_dry_run else ("VERIFY-ONLY" if args.verify_only else "EXECUTE"))
    logger.info("Source SQLite (read-only): %s", sqlite_path)
    logger.info("Target CSV dir: %s", csv_dir)

    checksum_before = sha256_file(sqlite_path)
    metadata, sorted_tables = load_metadata()
    storage = CsvStorageService(base_dir=csv_dir, metadata=metadata)
    sq_conn = open_sqlite_readonly(sqlite_path)

    summary: dict[str, Any] = {
        "mode": "dry-run" if is_dry_run else ("verify-only" if args.verify_only else "execute"),
        "source_alembic_revision": None,
        "excluded_emails": sorted(exclude_emails),
        "tables": {},
        "total_source_rows": 0,
        "total_exported_rows": 0,
        "total_excluded_rows": 0,
        "failed_records": 0,
    }

    try:
        rev = sq_conn.execute("SELECT version_num FROM alembic_version").fetchone()
        summary["source_alembic_revision"] = rev[0] if rev else None
        logger.info("Source Alembic revision: %s (excluded from CSV export)", summary["source_alembic_revision"])

        excluded_ids = ensure_excluded_users_unreferenced(sq_conn, sorted_tables, exclude_emails)
        logger.info("Verified excluded user IDs %s have 0 FK references.", excluded_ids)

        expected_counts: dict[str, int] = {}
        staged_rows: dict[str, list[dict[str, Any]]] = {}

        for table in sorted_tables:
            rows, excl = export_table_rows(sq_conn, table, exclude_emails)
            staged_rows[table.name] = rows
            expected_counts[table.name] = len(rows)
            summary["tables"][table.name] = {
                "source_count": len(rows) + excl,
                "excluded_count": excl,
                "exported_count": len(rows),
            }
            summary["total_source_rows"] += len(rows) + excl
            summary["total_excluded_rows"] += excl
            summary["total_exported_rows"] += len(rows)

        if args.verify_only:
            ok, errs = verify_csv_export(storage, expected_counts)
            if not ok:
                for e in errs:
                    logger.error("[FAIL] %s", e)
                return 2
            logger.info("[PASS] All %d CSV tables verified (%d records, PKs & FKs valid).", len(sorted_tables), summary["total_exported_rows"])
            return 0

        if is_dry_run:
            for t in sorted_tables:
                info = summary["tables"][t.name]
                logger.info("  %-28s | source=%4d | excluded=%d | export=%4d", t.name, info["source_count"], info["excluded_count"], info["exported_count"])
            logger.info("DRY-RUN complete: %d source rows -> %d CSV rows (%d excluded). Zero files written.", summary["total_source_rows"], summary["total_exported_rows"], summary["total_excluded_rows"])
            return 0

        # Guard against silently overwriting existing CSV exports
        existing_csvs = list(csv_dir.glob("*.csv")) if csv_dir.exists() else []
        if existing_csvs:
            if not args.backup_existing:
                raise RuntimeError(
                    f"Target CSV directory '{csv_dir}' already contains {len(existing_csvs)} CSV file(s). "
                    "Pass --backup-existing to create a backup before overwriting."
                )
            backup_existing_csv_dir(csv_dir, args.backup_dir.resolve())

        csv_dir.mkdir(parents=True, exist_ok=True)
        for table in sorted_tables:
            count = storage.write_all_records(table.name, staged_rows[table.name], validate_fks=False)
            logger.info("[EXPORTED] %-26s : %4d rows -> %s.csv", table.name, count, table.name)

        ok, errs = verify_csv_export(storage, expected_counts)
        if not ok:
            summary["failed_records"] = len(errs)
            for e in errs:
                logger.error("[VERIFY FAIL] %s", e)
            return 2

        summary_path = args.backup_dir.resolve() / "last_csv_migration_summary.json"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        logger.info("Migration summary written to: %s", summary_path)
        logger.info(
            "SQLite-to-CSV export & verification PASSED: %d tables, %d exported rows (%d excluded).",
            len(sorted_tables),
            summary["total_exported_rows"],
            summary["total_excluded_rows"],
        )
        return 0
    finally:
        sq_conn.close()
        checksum_after = sha256_file(sqlite_path)
        logger.info("Source SHA-256 (before): %s", checksum_before)
        logger.info("Source SHA-256 (after) : %s", checksum_after)
        if checksum_before != checksum_after:
            logger.critical("WARNING: Source SQLite checksum changed!")


if __name__ == "__main__":
    sys.exit(main())
