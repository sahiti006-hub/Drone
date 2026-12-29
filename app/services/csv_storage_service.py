"""Local-Only CSV Storage Layer for DroneDispatch.

Provides atomic, file-locked, type-safe CRUD operations over UTF-8 CSV files
representing all DroneDispatch SQLAlchemy application tables.

Designed exclusively for local development (STORAGE_BACKEND=csv). Never enabled
in production or on Vercel.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator

import sqlalchemy as sa

logger = logging.getLogger(__name__)

# Cross-platform file locking
if os.name == "nt":
    import msvcrt
else:
    import fcntl


# ---------------------------------------------------------------------------
# Explicit Exceptions (Never silently swallow storage errors)
# ---------------------------------------------------------------------------

class CsvStorageError(RuntimeError):
    """Base error for CSV storage layer failures."""


class CsvFileNotFoundError(CsvStorageError):
    """Raised when an expected table CSV file does not exist."""


class CsvCorruptedError(CsvStorageError):
    """Raised when a CSV file has invalid headers, malformed rows, or bad field values."""


class CsvDuplicateKeyError(CsvStorageError):
    """Raised when inserting or updating a record would create a duplicate primary key."""


class CsvForeignKeyError(CsvStorageError):
    """Raised when a foreign-key constraint is violated on insert, update, or delete."""


class CsvValidationError(CsvStorageError):
    """Raised when a record fails schema, nullability, or type validation."""


# ---------------------------------------------------------------------------
# Module-level thread lock registry (paired with OS-level advisory file locks)
# ---------------------------------------------------------------------------

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    resolved = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


@contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire both an in-process RLock and an OS-level exclusive lock on a sidecar file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tlock = _get_thread_lock(lock_path)
    with tlock:
        fh = lock_path.open("a+b")
        try:
            if os.name == "nt":
                fh.seek(0)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


# ---------------------------------------------------------------------------
# Type Serialization & Deserialization
# ---------------------------------------------------------------------------

def serialize_value(col: sa.Column, val: Any) -> str:
    """Serialize a typed Python value into a canonical UTF-8 CSV cell string."""
    if val is None:
        return ""

    ctype = col.type
    if isinstance(ctype, sa.Boolean):
        if isinstance(val, bool):
            return "true" if val else "false"
        if val in (0, 1):
            return "true" if bool(val) else "false"
        raw = str(val).strip().lower()
        if raw in ("true", "1", "yes"):
            return "true"
        if raw in ("false", "0", "no"):
            return "false"
        raise CsvValidationError(f"Invalid boolean value for '{col.name}': {val!r}")

    if isinstance(ctype, sa.Numeric):
        try:
            d = Decimal(str(val))
        except InvalidOperation as exc:
            raise CsvValidationError(f"Invalid numeric value for '{col.name}': {val!r}") from exc
        if ctype.scale is not None:
            quant = Decimal(10) ** -ctype.scale
            d = d.quantize(quant)
        return format(d, "f")

    if isinstance(ctype, sa.Integer):
        try:
            if isinstance(val, bool):
                raise ValueError("bool is not integer")
            return str(int(val))
        except (ValueError, TypeError) as exc:
            raise CsvValidationError(f"Invalid integer value for '{col.name}': {val!r}") from exc

    if isinstance(ctype, sa.Float):
        try:
            return repr(float(val))
        except (ValueError, TypeError) as exc:
            raise CsvValidationError(f"Invalid float value for '{col.name}': {val!r}") from exc

    if isinstance(ctype, sa.DateTime):
        if isinstance(val, datetime):
            dt = val
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt.isoformat(sep=" ")
        raw = str(val).strip()
        if not raw:
            return ""
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.isoformat(sep=" ")

    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)

    # Validate JSON columns on write if non-empty
    text = str(val)
    if col.name.endswith("_json") and text != "":
        try:
            json.loads(text)
        except ValueError as exc:
            raise CsvValidationError(f"Invalid JSON value for '{col.name}'.") from exc
    return text


def deserialize_value(col: sa.Column, raw: str | None) -> Any:
    """Deserialize a UTF-8 CSV cell string back into its SQLAlchemy Python type."""
    if raw is None or raw == "":
        return None

    ctype = col.type
    try:
        if isinstance(ctype, sa.Boolean):
            low = raw.strip().lower()
            if low in ("true", "1", "yes"):
                return True
            if low in ("false", "0", "no"):
                return False
            raise ValueError(f"expected boolean, got {raw!r}")

        if isinstance(ctype, sa.Numeric):
            d = Decimal(raw.strip())
            if ctype.scale is not None:
                d = d.quantize(Decimal(10) ** -ctype.scale)
            return d

        if isinstance(ctype, sa.Integer):
            return int(raw.strip())

        if isinstance(ctype, sa.Float):
            return float(raw.strip())

        if isinstance(ctype, sa.DateTime):
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt

        if col.name.endswith("_json"):
            # Validate JSON integrity while preserving exact string representation used by SQLAlchemy Text columns
            json.loads(raw)
        return raw
    except (ValueError, InvalidOperation) as exc:
        raise CsvCorruptedError(
            f"Corrupted value in CSV column '{col.table.name}.{col.name}': {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Main CSV Storage Service
# ---------------------------------------------------------------------------

class CsvStorageService:
    """Reusable, atomic, file-locked CSV storage service backed by SQLAlchemy metadata."""

    def __init__(self, base_dir: str | Path, metadata: sa.MetaData):
        self.base_dir = Path(base_dir).resolve()
        self.metadata = metadata
        self._tables: dict[str, sa.Table] = {t.name: t for t in metadata.sorted_tables}
        self._sorted_tables: list[sa.Table] = list(metadata.sorted_tables)
        self._child_fks: dict[str, list[tuple[str, str, str, str | None]]] = {name: [] for name in self._tables}
        for t in self._sorted_tables:
            for fk in t.foreign_keys:
                parent_name = fk.column.table.name
                if parent_name in self._child_fks:
                    self._child_fks[parent_name].append((t.name, fk.parent.name, fk.column.name, fk.ondelete))

    @property
    def table_names(self) -> list[str]:
        return [t.name for t in self._sorted_tables]

    @property
    def sorted_tables(self) -> list[sa.Table]:
        return list(self._sorted_tables)

    def _get_table(self, table_name: str) -> sa.Table:
        table = self._tables.get(table_name)
        if table is None:
            raise CsvValidationError(f"Unknown storage table: '{table_name}'.")
        return table

    def _table_path(self, table_name: str) -> Path:
        self._get_table(table_name)
        candidate = (self.base_dir / f"{table_name}.csv").resolve()
        if candidate.parent != self.base_dir:
            raise CsvValidationError(f"Invalid table path for '{table_name}'.")
        return candidate

    def _lock_path(self, table_name: str) -> Path:
        return self.base_dir / ".locks" / f"{table_name}.lock"

    def _pk_column(self, table: sa.Table) -> str:
        pks = [c.name for c in table.primary_key.columns]
        if len(pks) != 1:
            raise CsvValidationError(f"Table '{table.name}' does not have a single primary key column.")
        return pks[0]

    def _read_unlocked(self, table: sa.Table) -> list[dict[str, Any]]:
        path = self._table_path(table.name)
        if not path.exists():
            raise CsvFileNotFoundError(
                f"CSV storage file missing for table '{table.name}': {path}"
            )

        expected_cols = [c.name for c in table.columns]
        pk_col = self._pk_column(table)
        seen_pks: set[Any] = set()
        records: list[dict[str, Any]] = []

        try:
            with path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.reader(fh)
                header = next(reader, None)
                if header is None:
                    raise CsvCorruptedError(f"CSV file '{path.name}' is completely empty (missing header row).")
                if header != expected_cols:
                    raise CsvCorruptedError(
                        f"CSV header mismatch in '{path.name}'. "
                        f"Expected {expected_cols}, found {header}."
                    )

                for line_no, raw_row in enumerate(reader, start=2):
                    if not raw_row:
                        continue
                    if len(raw_row) != len(expected_cols):
                        raise CsvCorruptedError(
                            f"Malformed CSV row in '{path.name}' at line {line_no}: "
                            f"expected {len(expected_cols)} columns, found {len(raw_row)}."
                        )
                    rec: dict[str, Any] = {}
                    for col, raw_val in zip(table.columns, raw_row):
                        rec[col.name] = deserialize_value(col, raw_val)
                    pk_val = rec[pk_col]
                    if pk_val is None:
                        raise CsvCorruptedError(f"NULL primary key '{pk_col}' in '{path.name}' at line {line_no}.")
                    if pk_val in seen_pks:
                        raise CsvCorruptedError(f"Duplicate primary key '{pk_col}={pk_val}' in '{path.name}' at line {line_no}.")
                    seen_pks.add(pk_val)
                    records.append(rec)
        except CsvStorageError:
            raise
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            raise CsvCorruptedError(f"Failed reading CSV file '{path.name}': {exc}") from exc

        return records

    def _write_unlocked(self, table: sa.Table, records: list[dict[str, Any]]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        path = self._table_path(table.name)
        cols = list(table.columns)
        col_names = [c.name for c in cols]
        pk_col = self._pk_column(table)

        seen_pks: set[Any] = set()
        serialized_rows: list[list[str]] = []
        for rec in records:
            pk_val = rec.get(pk_col)
            if pk_val is None:
                raise CsvValidationError(f"Missing primary key '{pk_col}' in table '{table.name}'.")
            if pk_val in seen_pks:
                raise CsvDuplicateKeyError(f"Duplicate primary key '{pk_col}={pk_val}' in table '{table.name}'.")
            seen_pks.add(pk_val)

            row_out: list[str] = []
            for col in cols:
                val = rec.get(col.name)
                if val is None and not col.nullable:
                    raise CsvValidationError(
                        f"NOT NULL violation for '{table.name}.{col.name}' (pk={pk_val})."
                    )
                row_out.append(serialize_value(col, val))
            serialized_rows.append(row_out)

        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=f".{table.name}.", suffix=".tmp", dir=str(self.base_dir))
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as tmp_fh:
                writer = csv.writer(tmp_fh, lineterminator="\n")
                writer.writerow(col_names)
                writer.writerows(serialized_rows)
                tmp_fh.flush()
                os.fsync(tmp_fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        except OSError as exc:
            raise CsvStorageError(f"Atomic write failed for CSV table '{table.name}': {exc}") from exc
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _validate_foreign_keys(self, table: sa.Table, record: dict[str, Any]) -> None:
        for fk in table.foreign_keys:
            fk_val = record.get(fk.parent.name)
            if fk_val is None:
                continue
            parent_table = fk.column.table.name
            parent_col = fk.column.name
            parent_rows = self.read_records(parent_table)
            if not any(r.get(parent_col) == fk_val for r in parent_rows):
                raise CsvForeignKeyError(
                    f"Foreign key violation: {table.name}.{fk.parent.name}={fk_val} "
                    f"references missing {parent_table}.{parent_col}."
                )

    def _check_child_references_before_delete(self, table: sa.Table, record_id: Any) -> None:
        for child_tbl, child_col, parent_col, ondelete in self._child_fks.get(table.name, []):
            if parent_col != self._pk_column(table):
                continue
            if not self._table_path(child_tbl).exists():
                continue
            child_rows = self.read_records(child_tbl)
            matching = [r for r in child_rows if r.get(child_col) == record_id]
            if matching:
                raise CsvForeignKeyError(
                    f"Cannot delete {table.name}.id={record_id}: referenced by {len(matching)} "
                    f"row(s) in '{child_tbl}.{child_col}' (ondelete={ondelete or 'RESTRICT'})."
                )

    def _normalize_record_input(self, table: sa.Table, record: dict[str, Any], allow_missing_pk: bool = False) -> dict[str, Any]:
        pk_col = self._pk_column(table)
        unknown_keys = set(record.keys()) - {c.name for c in table.columns}
        if unknown_keys:
            raise CsvValidationError(f"Unknown column(s) for '{table.name}': {sorted(unknown_keys)}")

        normalized: dict[str, Any] = {}
        for col in table.columns:
            if col.name in record:
                raw_val = record[col.name]
                if raw_val is None:
                    normalized[col.name] = None
                else:
                    # Round-trip through serialize -> deserialize to guarantee strict type validity
                    s = serialize_value(col, raw_val)
                    normalized[col.name] = deserialize_value(col, s) if s != "" else ("" if isinstance(col.type, (sa.String, sa.Text)) and col.nullable is False else None)
            elif col.name == pk_col and allow_missing_pk:
                normalized[col.name] = None
            else:
                normalized[col.name] = None
        return normalized

    # -----------------------------------------------------------------------
    # Public Required API
    # -----------------------------------------------------------------------

    def ensure_table_file(self, table_name: str) -> Path:
        """Create an empty CSV file with the correct header if it does not yet exist."""
        table = self._get_table(table_name)
        path = self._table_path(table_name)
        with _exclusive_file_lock(self._lock_path(table_name)):
            if not path.exists():
                self._write_unlocked(table, [])
        return path

    def read_records(self, table_name: str) -> list[dict[str, Any]]:
        """Read and deserialize all records from the table CSV file."""
        table = self._get_table(table_name)
        with _exclusive_file_lock(self._lock_path(table_name)):
            return self._read_unlocked(table)

    def get_record(self, table_name: str, record_id: Any) -> dict[str, Any] | None:
        """Return a single record by primary key ID, or None if absent."""
        table = self._get_table(table_name)
        pk_col = self._pk_column(table)
        for rec in self.read_records(table_name):
            if rec.get(pk_col) == record_id:
                return rec
        return None

    def get_next_id(self, table_name: str) -> int:
        """Return MAX(id) + 1 for the specified table (1 if empty)."""
        table = self._get_table(table_name)
        pk_col = self._pk_column(table)
        records = self.read_records(table_name)
        if not records:
            return 1
        return max(int(r[pk_col]) for r in records) + 1

    def search_records(self, table_name: str, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Filter records matching all key=value pairs in filters (exact equality)."""
        table = self._get_table(table_name)
        records = self.read_records(table_name)
        if not filters:
            return records
        valid_cols = {c.name for c in table.columns}
        unknown = set(filters.keys()) - valid_cols
        if unknown:
            raise CsvValidationError(f"Unknown filter column(s) for '{table_name}': {sorted(unknown)}")
        return [rec for rec in records if all(rec.get(k) == v for k, v in filters.items())]

    def insert_record(self, table_name: str, record: dict[str, Any], validate_fks: bool = True) -> dict[str, Any]:
        """Validate and atomically append a new record to the table CSV file."""
        table = self._get_table(table_name)
        pk_col = self._pk_column(table)
        normalized = self._normalize_record_input(table, record, allow_missing_pk=True)

        if validate_fks:
            self._validate_foreign_keys(table, normalized)

        with _exclusive_file_lock(self._lock_path(table_name)):
            records = self._read_unlocked(table)
            if normalized[pk_col] is None:
                normalized[pk_col] = (max((int(r[pk_col]) for r in records), default=0) + 1)
            if any(r[pk_col] == normalized[pk_col] for r in records):
                raise CsvDuplicateKeyError(
                    f"Duplicate primary key '{pk_col}={normalized[pk_col]}' in table '{table_name}'."
                )
            records.append(normalized)
            self._write_unlocked(table, records)
        return dict(normalized)

    def update_record(
        self,
        table_name: str,
        record_id: Any,
        updates: dict[str, Any],
        validate_fks: bool = True,
    ) -> dict[str, Any]:
        """Update an existing record atomically and return the updated copy."""
        table = self._get_table(table_name)
        pk_col = self._pk_column(table)
        unknown = set(updates.keys()) - {c.name for c in table.columns}
        if unknown:
            raise CsvValidationError(f"Unknown update column(s) for '{table_name}': {sorted(unknown)}")

        with _exclusive_file_lock(self._lock_path(table_name)):
            records = self._read_unlocked(table)
            target_idx = next((i for i, r in enumerate(records) if r[pk_col] == record_id), None)
            if target_idx is None:
                raise CsvValidationError(f"Record '{table_name}.{pk_col}={record_id}' not found.")

            merged = dict(records[target_idx])
            merged.update(updates)
            if merged[pk_col] != record_id and any(r[pk_col] == merged[pk_col] for r in records):
                raise CsvDuplicateKeyError(
                    f"Duplicate primary key '{pk_col}={merged[pk_col]}' in table '{table_name}'."
                )
            normalized = self._normalize_record_input(table, merged, allow_missing_pk=False)
            records[target_idx] = normalized
            if validate_fks:
                # Check FKs outside this lock carefully — avoid deadlock when self-referencing
                for fk in table.foreign_keys:
                    fk_val = normalized.get(fk.parent.name)
                    if fk_val is None:
                        continue
                    if fk.column.table.name == table_name:
                        if not any(r.get(fk.column.name) == fk_val for r in records):
                            raise CsvForeignKeyError(
                                f"Foreign key violation: {table_name}.{fk.parent.name}={fk_val}."
                            )
                    else:
                        parent_rows = self.read_records(fk.column.table.name)
                        if not any(r.get(fk.column.name) == fk_val for r in parent_rows):
                            raise CsvForeignKeyError(
                                f"Foreign key violation: {table_name}.{fk.parent.name}={fk_val} "
                                f"references missing {fk.column.table.name}.{fk.column.name}."
                            )
            self._write_unlocked(table, records)
        return dict(normalized)

    def delete_record(self, table_name: str, record_id: Any, check_fks: bool = True) -> bool:
        """Delete a record by primary key atomically. Returns True if deleted, False if absent."""
        table = self._get_table(table_name)
        pk_col = self._pk_column(table)
        if check_fks:
            self._check_child_references_before_delete(table, record_id)

        with _exclusive_file_lock(self._lock_path(table_name)):
            records = self._read_unlocked(table)
            new_records = [r for r in records if r[pk_col] != record_id]
            if len(new_records) == len(records):
                return False
            self._write_unlocked(table, new_records)
        return True

    def write_all_records(self, table_name: str, records: list[dict[str, Any]], validate_fks: bool = False) -> int:
        """Atomically replace a table's CSV file contents with validated records."""
        table = self._get_table(table_name)
        pk_col = self._pk_column(table)
        normalized_list = [
            self._normalize_record_input(table, rec, allow_missing_pk=False)
            for rec in records
        ]
        # Verify uniqueness before writing
        seen = set()
        for rec in normalized_list:
            pk = rec[pk_col]
            if pk in seen:
                raise CsvDuplicateKeyError(f"Duplicate primary key '{pk_col}={pk}' in table '{table_name}'.")
            seen.add(pk)

        if validate_fks:
            for rec in normalized_list:
                self._validate_foreign_keys(table, rec)

        with _exclusive_file_lock(self._lock_path(table_name)):
            self._write_unlocked(table, normalized_list)
        return len(normalized_list)
