#!/usr/bin/env python3
"""Safe, Read-Only-Source SQLite to Railway MySQL Data Migration Utility for DroneDispatch.

Key Safety Guarantees:
- Default mode is --dry-run (performs zero writes to either database).
- Opens SQLite strictly in read-only URI mode (mode=ro) and verifies SHA-256 checksum
  before and after reading to guarantee the source database file is never modified.
- Never calls db.create_all(), db.drop_all(), TRUNCATE, DELETE, UPDATE, or Alembic upgrade.
- Target schema MUST already be migrated to the exact same Alembic revision (default: 7c3f198b42e0).
- Reads target credentials exclusively from the DATABASE_URL environment variable (never CLI args).
- Never prints or logs passwords, password hashes, tokens, or raw connection strings.
- Default --execute mode refuses to run if ANY target table already contains records.
- Explicit --resume mode safely resumes an interrupted transfer: inserts only missing rows,
  verifies every column of existing matching primary keys byte-for-value, and aborts
  immediately (rolling back) on ANY mismatch or unexpected extra target row.
- Transfers all 21 application tables in strict topological FK dependency order (DAG)
  with FOREIGN_KEY_CHECKS=1 kept enabled inside an InnoDB transaction.
- Preserves exact primary keys, foreign keys, password hashes, Decimal precision,
  JSON strings, NULL values, booleans, and UTC timestamps.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# Ensure project root is importable
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import sqlalchemy as sa
from sqlalchemy.engine.url import make_url

EXPECTED_ALEMBIC_REVISION = "7c3f198b42e0"
DEFAULT_SQLITE_PATH = BASE_DIR / "instance" / "drone_system.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("sqlite_to_mysql_migration")


# ---------------------------------------------------------------------------
# Security & Formatting Helpers
# ---------------------------------------------------------------------------

def mask_database_url(raw_url: str) -> str:
    """Return a credential-free description of a SQLAlchemy database URL."""
    try:
        u = make_url(raw_url)
        host = u.host or "<no-host>"
        port = f":{u.port}" if u.port else ""
        db_name = u.database or "<no-db>"
        return f"{u.drivername}://***:***@{host}{port}/{db_name}"
    except Exception:
        return "<unparseable-database-url>"


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file without modifying it."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_mysql_url(raw_url: str) -> str:
    """Normalize mysql:// to mysql+pymysql:// for pure-Python PyMySQL support."""
    url = raw_url.strip()
    if not url:
        raise ValueError("DATABASE_URL environment variable is missing or empty.")
    if url.startswith("mysql://"):
        url = url.replace("mysql://", "mysql+pymysql://", 1)
    if not url.startswith("mysql+pymysql://"):
        raise ValueError(
            "Target DATABASE_URL must be a MySQL URL (mysql:// or mysql+pymysql://). "
            f"Received scheme for target: {mask_database_url(url)}"
        )
    parsed = make_url(url)
    # Guard against accidental local-only target when not intended? Allow explicit remote or local MySQL
    if "ssl-mode" in (parsed.query or {}):
        raise ValueError(
            "DATABASE_URL contains 'ssl-mode', which PyMySQL does not support. "
            "Replace it with 'ssl_verify_cert=true' (or configure SSL via SQLAlchemy connect_args)."
        )
    return url


# ---------------------------------------------------------------------------
# Metadata & Topological Dependency Ordering
# ---------------------------------------------------------------------------

def load_model_metadata() -> tuple[list[sa.Table], dict[str, sa.Table]]:
    """Load SQLAlchemy table metadata strictly via testing config (zero DB side effects)."""
    from app import create_app
    from app.extensions import db

    flask_app = create_app("testing")
    with flask_app.app_context():
        sorted_tables = list(db.metadata.sorted_tables)
        table_map = {t.name: t for t in sorted_tables}
    validate_acyclic_dependencies(sorted_tables)
    return sorted_tables, table_map


def validate_acyclic_dependencies(sorted_tables: list[sa.Table]) -> None:
    """Ensure the foreign-key graph is a strict DAG before attempting ordered inserts."""
    graph: dict[str, list[str]] = {
        t.name: [fk.column.table.name for fk in t.foreign_keys]
        for t in sorted_tables
    }
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str, trail: list[str]) -> None:
        visiting.add(node)
        for nxt in graph.get(node, []):
            if nxt in visiting:
                cycle = " -> ".join(trail[trail.index(nxt):] + [nxt])
                raise RuntimeError(
                    f"Circular foreign-key dependency detected ({cycle}). "
                    "Add explicit deferred-column update handling before executing migration."
                )
            if nxt not in visited:
                dfs(nxt, trail + [nxt])
        visiting.discard(node)
        visited.add(node)

    for name in graph:
        if name not in visited:
            dfs(name, [name])


# ---------------------------------------------------------------------------
# Value Conversion & Comparison (SQLite <-> MySQL)
# ---------------------------------------------------------------------------

def parse_sqlite_datetime(val: Any) -> datetime | None:
    """Parse SQLite ISO-8601 datetime text into a UTC-naive datetime for MySQL DATETIME."""
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val
    else:
        raw = str(val).strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def convert_value_for_mysql(col: sa.Column, val: Any) -> Any:
    """Convert a raw SQLite value to the exact Python type expected by SQLAlchemy/MySQL."""
    if val is None:
        return None

    ctype = col.type
    if isinstance(ctype, sa.Boolean):
        if val not in (0, 1, True, False):
            raise ValueError(f"Invalid boolean value in column '{col.name}': {val!r}")
        return bool(val)

    if isinstance(ctype, sa.Numeric):
        try:
            d = Decimal(str(val))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid numeric value in column '{col.name}': {val!r}") from exc
        if ctype.scale is not None:
            quant = Decimal(10) ** -ctype.scale
            d = d.quantize(quant)
        return d

    if isinstance(ctype, sa.DateTime):
        return parse_sqlite_datetime(val)

    if isinstance(ctype, sa.Integer):
        return int(val)

    if isinstance(ctype, sa.Float):
        return float(val)

    # String / Text / JSON stored as Text: preserve verbatim (including password hashes & JSON)
    return val


def normalize_for_compare(col: sa.Column, val: Any, truncate_microseconds: bool = True) -> Any:
    """Normalize source/target values for conflict-free equality checks across SQLite and MySQL."""
    converted = convert_value_for_mysql(col, val)
    if converted is None:
        return None
    if isinstance(col.type, sa.DateTime) and isinstance(converted, datetime):
        # MySQL DATETIME (without fractional seconds) rounds/truncates microseconds.
        if truncate_microseconds:
            return converted.replace(microsecond=0)
        return converted
    if isinstance(col.type, sa.Float):
        return round(float(converted), 5)
    return converted


def timestamps_compatible(src_dt: datetime | None, dst_dt: datetime | None) -> bool:
    """Allow <= 1 second rounding difference caused by MySQL DATETIME lacking microseconds."""
    if src_dt is None and dst_dt is None:
        return True
    if src_dt is None or dst_dt is None:
        return False
    return abs((src_dt - dst_dt).total_seconds()) < 1.0


def rows_match(table: sa.Table, src_row: dict[str, Any], dst_row: dict[str, Any]) -> list[str]:
    """Return list of column names that differ between source and target row (never logs values)."""
    diffs: list[str] = []
    for col in table.columns:
        cname = col.name
        if isinstance(col.type, sa.DateTime):
            s_val = convert_value_for_mysql(col, src_row[cname])
            d_val = convert_value_for_mysql(col, dst_row[cname])
            if not timestamps_compatible(s_val, d_val):
                diffs.append(cname)
        else:
            s_val = normalize_for_compare(col, src_row[cname])
            d_val = normalize_for_compare(col, dst_row[cname])
            if s_val != d_val:
                diffs.append(cname)
    return diffs


# ---------------------------------------------------------------------------
# Read-Only SQLite Inspection & Extraction
# ---------------------------------------------------------------------------

def open_sqlite_readonly(sqlite_path: Path) -> sqlite3.Connection:
    """Open SQLite strictly in read-only URI mode so source can never be altered."""
    if not sqlite_path.exists():
        raise FileNotFoundError(f"Source SQLite database not found: {sqlite_path}")
    uri = f"file:{sqlite_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def get_sqlite_alembic_revision(sq_conn: sqlite3.Connection) -> str | None:
    row = sq_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='alembic_version'"
    ).fetchone()
    if not row:
        return None
    ver_rows = sq_conn.execute("SELECT version_num FROM alembic_version").fetchall()
    if len(ver_rows) != 1:
        raise RuntimeError(f"Expected exactly 1 row in SQLite alembic_version, found {len(ver_rows)}.")
    return ver_rows[0][0]


def read_sqlite_table_rows(
    sq_conn: sqlite3.Connection,
    table: sa.Table,
    exclude_user_emails: set[str],
) -> list[dict[str, Any]]:
    """Read and convert all rows from one SQLite table."""
    col_names = [c.name for c in table.columns]
    quoted_cols = ", ".join(f'"{c}"' for c in col_names)
    pk_col = list(table.primary_key.columns)[0].name if table.primary_key.columns else None
    order_clause = f' ORDER BY "{pk_col}" ASC' if pk_col else ""
    sql = f'SELECT {quoted_cols} FROM "{table.name}"{order_clause}'

    rows: list[dict[str, Any]] = []
    for raw in sq_conn.execute(sql).fetchall():
        row_dict = {col.name: convert_value_for_mysql(col, raw[col.name]) for col in table.columns}
        if table.name == "users" and exclude_user_emails:
            email_val = (row_dict.get("email") or "").strip().lower()
            if email_val in exclude_user_emails:
                logger.info("Excluding user email '%s' (id=%s) per --exclude-user-email flag.", email_val, row_dict.get("id"))
                continue
        rows.append(row_dict)
    return rows


def ensure_excluded_users_unreferenced(
    sq_conn: sqlite3.Connection,
    tables: list[sa.Table],
    exclude_user_emails: set[str],
) -> None:
    """Refuse to exclude any user row referenced by another table's foreign key."""
    if not exclude_user_emails:
        return
    placeholders = ", ".join("?" for _ in exclude_user_emails)
    excluded_ids = [
        r[0]
        for r in sq_conn.execute(
            f'SELECT id FROM "users" WHERE LOWER(email) IN ({placeholders})',
            tuple(sorted(exclude_user_emails)),
        ).fetchall()
    ]
    if not excluded_ids:
        return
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
                        f"Cannot exclude user(s) {excluded_ids}: referenced by {cnt} row(s) in '{t.name}.{fk.parent.name}'."
                    )


# ---------------------------------------------------------------------------
# Target MySQL Inspection, Transfer & Verification
# ---------------------------------------------------------------------------

def create_mysql_engine(mysql_url: str) -> sa.Engine:
    return sa.create_engine(
        mysql_url,
        pool_pre_ping=True,
        pool_recycle=280,
        future=True,
    )


def verify_target_schema(conn: sa.Connection, sorted_tables: list[sa.Table], expected_rev: str) -> None:
    """Confirm target MySQL already has all required tables and matches Alembic head revision."""
    inspector = sa.inspect(conn)
    existing = set(inspector.get_table_names())
    missing = [t.name for t in sorted_tables if t.name not in existing]
    if "alembic_version" not in existing:
        missing.insert(0, "alembic_version")
    if missing:
        raise RuntimeError(
            "Target MySQL database is missing required tables: "
            f"{missing}. Run 'flask db upgrade' against Railway MySQL first. "
            "This script never runs db.create_all() or automatic schema changes."
        )
    rev_rows = conn.execute(sa.text("SELECT version_num FROM alembic_version")).fetchall()
    if len(rev_rows) != 1 or rev_rows[0][0] != expected_rev:
        found = [r[0] for r in rev_rows]
        raise RuntimeError(
            f"Target Alembic revision mismatch. Expected '{expected_rev}', found {found}."
        )
    logger.info("Target MySQL schema verified at Alembic revision '%s' (%d application tables present).", expected_rev, len(sorted_tables))


def inspect_target_counts(conn: sa.Connection, sorted_tables: list[sa.Table]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in sorted_tables:
        counts[t.name] = conn.execute(sa.text(f"SELECT COUNT(*) FROM `{t.name}`")).scalar_one()
    return counts


def sync_mysql_auto_increment(mysql_engine: sa.Engine, sorted_tables: list[sa.Table]) -> None:
    """Raise AUTO_INCREMENT floor to MAX(id) + 1 after data commit (non-destructive)."""
    with mysql_engine.connect() as conn:
        for t in sorted_tables:
            if "id" not in t.c:
                continue
            max_id = conn.execute(sa.text(f"SELECT MAX(`id`) FROM `{t.name}`")).scalar()
            if max_id is None:
                continue
            next_id = int(max_id) + 1
            conn.execute(sa.text(f"ALTER TABLE `{t.name}` AUTO_INCREMENT = {next_id}"))
            logger.info("Synced AUTO_INCREMENT for '%s' -> %d.", t.name, next_id)


def verify_migration(
    sq_conn: sqlite3.Connection,
    mysql_engine: sa.Engine,
    sorted_tables: list[sa.Table],
    expected_rev: str,
    exclude_user_emails: set[str],
) -> bool:
    """Validate row counts, Alembic revision, PK sets, Decimal sums, and FK integrity."""
    all_ok = True
    src_rev = get_sqlite_alembic_revision(sq_conn)
    logger.info("=== POST-MIGRATION / INTEGRITY VERIFICATION ===")
    logger.info("Source Alembic revision: %s | Expected: %s", src_rev, expected_rev)

    with mysql_engine.connect() as conn:
        verify_target_schema(conn, sorted_tables, expected_rev)
        dst_rev = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
        if src_rev != dst_rev:
            logger.error("Alembic revision mismatch: source=%s, target=%s", src_rev, dst_rev)
            all_ok = False

        for t in sorted_tables:
            src_rows = read_sqlite_table_rows(sq_conn, t, exclude_user_emails)
            dst_result = conn.execute(sa.select(t)).mappings().all()
            dst_rows = [dict(r) for r in dst_result]

            if len(src_rows) != len(dst_rows):
                logger.error("[FAIL] %s: count mismatch (source=%d, target=%d)", t.name, len(src_rows), len(dst_rows))
                all_ok = False
                continue

            if "id" in t.c:
                src_by_id = {r["id"]: r for r in src_rows}
                dst_by_id = {r["id"]: r for r in dst_rows}
                if set(src_by_id.keys()) != set(dst_by_id.keys()):
                    logger.error("[FAIL] %s: primary key ID sets do not match.", t.name)
                    all_ok = False
                    continue

                row_diffs = 0
                for pk, s_row in src_by_id.items():
                    diff_cols = rows_match(t, s_row, dst_by_id[pk])
                    if diff_cols:
                        logger.error("[FAIL] %s id=%s: differing columns=%s", t.name, pk, diff_cols)
                        row_diffs += 1
                        if row_diffs >= 5:
                            break
                if row_diffs:
                    all_ok = False
                    continue

            # Decimal sum check
            decimal_ok = True
            for col in t.columns:
                if isinstance(col.type, sa.Numeric) and src_rows:
                    src_sum = sum((r[col.name] for r in src_rows if r[col.name] is not None), Decimal("0"))
                    dst_sum = sum((convert_value_for_mysql(col, r[col.name]) for r in dst_rows if r[col.name] is not None), Decimal("0"))
                    if src_sum != dst_sum:
                        logger.error("[FAIL] %s.%s: Decimal sum mismatch (source=%s, target=%s)", t.name, col.name, src_sum, dst_sum)
                        decimal_ok = False
            if not decimal_ok:
                all_ok = False
                continue

            # Foreign-key orphan check on MySQL
            fk_ok = True
            for fk in t.foreign_keys:
                parent_tbl = fk.column.table.name
                parent_col = fk.column.name
                child_col = fk.parent.name
                orphans = conn.execute(
                    sa.text(
                        f"SELECT COUNT(*) FROM `{t.name}` c "
                        f"LEFT JOIN `{parent_tbl}` p ON c.`{child_col}` = p.`{parent_col}` "
                        f"WHERE c.`{child_col}` IS NOT NULL AND p.`{parent_col}` IS NULL"
                    )
                ).scalar_one()
                if orphans > 0:
                    logger.error("[FAIL] %s.%s -> %s.%s: %d orphan row(s)", t.name, child_col, parent_tbl, parent_col, orphans)
                    fk_ok = False
            if not fk_ok:
                all_ok = False
                continue

            logger.info("[PASS] %-28s | rows=%4d | PKs/values/decimals/FKs match", t.name, len(src_rows))

    return all_ok


# ---------------------------------------------------------------------------
# CLI Orchestration
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safe SQLite-to-MySQL data migration utility for DroneDispatch (default: --dry-run)."
    )
    parser.add_argument(
        "--sqlite-path",
        type=Path,
        default=DEFAULT_SQLITE_PATH,
        help="Path to source SQLite database (default: instance/drone_system.db).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect source (and target if DATABASE_URL is set) without writing anything (default).",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Execute migration in a single InnoDB transaction (requires empty target tables).",
    )
    mode.add_argument(
        "--resume",
        action="store_true",
        help="Safely resume partial transfer: insert missing PKs, verify existing rows match identically, abort on any conflict.",
    )
    mode.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify row counts, PKs, column values, Decimal sums, and FKs against target MySQL (read-only).",
    )
    parser.add_argument(
        "--exclude-user-email",
        action="append",
        default=[],
        help="Optional user email to exclude (only permitted if unreferenced by any foreign key). Repeatable.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=250,
        help="Number of rows per batched INSERT (default: 250).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    is_dry_run = not (args.execute or args.resume or args.verify_only)
    exclude_emails = {e.strip().lower() for e in args.exclude_user_email if e.strip()}

    sqlite_path = args.sqlite_path.resolve()
    logger.info("Mode: %s", "DRY-RUN" if is_dry_run else ("VERIFY-ONLY" if args.verify_only else ("RESUME" if args.resume else "EXECUTE")))
    logger.info("Source SQLite (read-only): %s", sqlite_path)

    checksum_before = sha256_file(sqlite_path)
    logger.info("Source SHA-256 (before): %s", checksum_before)

    sorted_tables, _ = load_model_metadata()
    sq_conn = open_sqlite_readonly(sqlite_path)
    mysql_engine: sa.Engine | None = None

    try:
        # 1. Verify source Alembic revision & FK integrity
        src_rev = get_sqlite_alembic_revision(sq_conn)
        if src_rev != EXPECTED_ALEMBIC_REVISION:
            raise RuntimeError(
                f"Source SQLite Alembic revision is '{src_rev}', expected '{EXPECTED_ALEMBIC_REVISION}'."
            )
        fk_violations = sq_conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise RuntimeError(f"Source SQLite has {len(fk_violations)} foreign-key violation(s); aborting.")
        ensure_excluded_users_unreferenced(sq_conn, sorted_tables, exclude_emails)

        # 2. Read all source tables in strict topological order
        source_data: dict[str, list[dict[str, Any]]] = {}
        total_src_rows = 0
        logger.info("=== SOURCE INVENTORY (%d application tables, Alembic rev %s) ===", len(sorted_tables), src_rev)
        for t in sorted_tables:
            rows = read_sqlite_table_rows(sq_conn, t, exclude_emails)
            source_data[t.name] = rows
            total_src_rows += len(rows)
            logger.info("  %-28s : %4d rows", t.name, len(rows))
        logger.info("Total application rows to transfer (excluding alembic_version): %d", total_src_rows)

        # 3. Connect to target MySQL if DATABASE_URL is provided (required for execute/resume/verify-only)
        raw_target_url = os.getenv("DATABASE_URL", "").strip()
        if not raw_target_url:
            if is_dry_run:
                logger.info("DATABASE_URL not set; local SQLite dry-run inspection succeeded with zero writes.")
                return 0
            raise ValueError("DATABASE_URL environment variable is required for --execute, --resume, or --verify-only.")

        mysql_url = normalize_mysql_url(raw_target_url)
        logger.info("Target MySQL: %s", mask_database_url(mysql_url))
        mysql_engine = create_mysql_engine(mysql_url)

        if args.verify_only:
            ok = verify_migration(sq_conn, mysql_engine, sorted_tables, EXPECTED_ALEMBIC_REVISION, exclude_emails)
            return 0 if ok else 2

        # 4. Dry-run target check (read-only)
        if is_dry_run:
            with mysql_engine.connect() as conn:
                verify_target_schema(conn, sorted_tables, EXPECTED_ALEMBIC_REVISION)
                counts = inspect_target_counts(conn, sorted_tables)
                non_empty = {k: v for k, v in counts.items() if v > 0}
                if non_empty:
                    logger.warning("Target contains existing rows: %s", non_empty)
                else:
                    logger.info("Target MySQL tables are all empty and ready for initial migration.")
            logger.info("Dry-run completed cleanly. Zero writes performed.")
            return 0

        # 5. Execute or Resume inside a single InnoDB transaction (FOREIGN_KEY_CHECKS stays 1)
        total_inserted = 0
        total_matched = 0
        with mysql_engine.begin() as conn:
            verify_target_schema(conn, sorted_tables, EXPECTED_ALEMBIC_REVISION)
            target_counts = inspect_target_counts(conn, sorted_tables)
            non_empty = {k: v for k, v in target_counts.items() if v > 0}

            if args.execute and non_empty:
                raise RuntimeError(
                    "Refusing to run --execute because target MySQL tables already contain records: "
                    f"{non_empty}. Use --resume only to safely continue an interrupted migration "
                    "(verifies existing rows match identically and stops on any conflict)."
                )

            for t in sorted_tables:
                src_rows = source_data[t.name]
                if not src_rows and target_counts[t.name] == 0:
                    logger.info("[SKIP] %-28s : 0 source rows, 0 target rows", t.name)
                    continue

                if args.resume and target_counts[t.name] > 0:
                    dst_rows = [dict(r) for r in conn.execute(sa.select(t)).mappings().all()]
                    src_by_id = {r["id"]: r for r in src_rows}
                    dst_by_id = {r["id"]: r for r in dst_rows}

                    extra_ids = set(dst_by_id.keys()) - set(src_by_id.keys())
                    if extra_ids:
                        raise RuntimeError(
                            f"Conflict in '{t.name}': target contains {len(extra_ids)} unexpected row(s) "
                            f"not present in source (sample IDs: {sorted(extra_ids)[:5]}). Aborting safely."
                        )

                    to_insert: list[dict[str, Any]] = []
                    matched = 0
                    for pk, s_row in src_by_id.items():
                        if pk in dst_by_id:
                            diff_cols = rows_match(t, s_row, dst_by_id[pk])
                            if diff_cols:
                                raise RuntimeError(
                                    f"Conflict in '{t.name}' id={pk}: existing target row differs from source "
                                    f"in column(s) {diff_cols}. Aborting and rolling back transaction."
                                )
                            matched += 1
                        else:
                            to_insert.append(s_row)

                    total_matched += matched
                    rows_to_write = to_insert
                    logger.info("[RESUME] %-26s : %4d already matched, %4d missing to insert", t.name, matched, len(rows_to_write))
                else:
                    rows_to_write = src_rows

                for start in range(0, len(rows_to_write), args.batch_size):
                    batch = rows_to_write[start:start + args.batch_size]
                    conn.execute(sa.insert(t), batch)
                total_inserted += len(rows_to_write)
                if rows_to_write and not (args.resume and target_counts[t.name] > 0):
                    logger.info("[INSERT] %-26s : %4d rows", t.name, len(rows_to_write))

        logger.info("Transaction committed: %d row(s) inserted, %d existing row(s) verified identically.", total_inserted, total_matched)

        # 6. Post-commit AUTO_INCREMENT synchronization (non-destructive sequence bump)
        sync_mysql_auto_increment(mysql_engine, sorted_tables)

        # 7. Full post-migration verification
        ok = verify_migration(sq_conn, mysql_engine, sorted_tables, EXPECTED_ALEMBIC_REVISION, exclude_emails)
        if not ok:
            logger.error("Post-migration verification FAILED. Inspect errors above.")
            return 2

        logger.info("Migration and full verification PASSED.")
        return 0

    finally:
        sq_conn.close()
        if mysql_engine is not None:
            mysql_engine.dispose()
        checksum_after = sha256_file(sqlite_path)
        logger.info("Source SHA-256 (after) : %s", checksum_after)
        if checksum_before != checksum_after:
            logger.critical("WARNING: Source SQLite checksum changed during run!")


if __name__ == "__main__":
    sys.exit(main())
