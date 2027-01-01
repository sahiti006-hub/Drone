"""Transparent SQLAlchemy <-> CSV Storage Synchronization Bridge (Local Dev Only).

Allows all existing DroneDispatch services, routes, relationships, and queries
to operate against UTF-8 CSV files in `data/csv/` without rewriting 20+ modules
or risking regressions in the SQLite/MySQL SQLAlchemy backend.

How it works:
1. On startup (only when STORAGE_BACKEND=csv in non-production, non-Vercel mode),
   SQLAlchemy binds to an ephemeral in-memory SQLite working index (`StaticPool`).
   No connection is made to instance/drone_system.db, MySQL, or PostgreSQL.
2. All 21 CSV files are read strictly via CsvStorageService and loaded into RAM
   in topological FK dependency order (raising loudly if any CSV is missing or corrupted).
3. SQLAlchemy session events capture every INSERT, UPDATE, and DELETE on flush,
   then atomically persist only the modified tables to CSV via CsvStorageService
   on commit() under a process-level RLock.
4. On rollback(), uncommitted changes are discarded cleanly.
"""

from __future__ import annotations

import logging
import threading
import weakref
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.services.csv_storage_service import CsvStorageError, CsvStorageService

logger = logging.getLogger(__name__)

_BRIDGE_LOCK = threading.RLock()
_LISTENERS_ATTACHED = False
_ENGINE_STORAGES: "weakref.WeakKeyDictionary[sa.Engine, CsvStorageService]" = weakref.WeakKeyDictionary()


def _ensure_session_listeners() -> None:
    """Attach global SQLAlchemy Session listeners once per process."""
    global _LISTENERS_ATTACHED
    with _BRIDGE_LOCK:
        if _LISTENERS_ATTACHED:
            return

        def _resolve_storage(session: Session) -> CsvStorageService | None:
            bind = session.bind
            if bind is not None:
                return _ENGINE_STORAGES.get(bind)
            try:
                resolved = session.get_bind()
                if resolved is not None:
                    return _ENGINE_STORAGES.get(resolved)
            except Exception:
                pass
            return None

        @event.listens_for(Session, "after_flush")
        def _track_dirty_tables(session: Session, flush_context: Any) -> None:
            storage = _resolve_storage(session)
            if storage is None:
                return
            dirty: set[str] = session.info.setdefault("_csv_dirty_tables", set())
            for obj in list(session.new) + list(session.dirty) + list(session.deleted):
                tbl = getattr(obj, "__table__", None)
                if tbl is not None and tbl.name in storage.table_names:
                    dirty.add(tbl.name)

        @event.listens_for(Session, "before_commit")
        def _persist_dirty_tables(session: Session) -> None:
            storage = _resolve_storage(session)
            if storage is None:
                return
            dirty: set[str] = session.info.setdefault("_csv_dirty_tables", set())
            for obj in list(session.new) + list(session.dirty) + list(session.deleted):
                tbl = getattr(obj, "__table__", None)
                if tbl is not None and tbl.name in storage.table_names:
                    dirty.add(tbl.name)
            if not dirty:
                return
            # Flush pending ORM objects so conn.execute(select(table)) sees every row
            if session.new or session.dirty or session.deleted:
                session.flush()

            ordered = [t for t in storage.sorted_tables if t.name in dirty]
            with _BRIDGE_LOCK:
                try:
                    conn = session.connection()
                    for table in ordered:
                        rows = [dict(r) for r in conn.execute(sa.select(table)).mappings().all()]
                        storage.write_all_records(table.name, rows, validate_fks=False)
                    logger.debug("Synced %d modified table(s) to CSV storage: %s", len(ordered), [t.name for t in ordered])
                except Exception as exc:
                    logger.error("Failed persisting changes to CSV storage: %s", exc, exc_info=True)
                    raise CsvStorageError(f"Failed writing changes to CSV storage: {exc}") from exc

        @event.listens_for(Session, "after_commit")
        def _clear_dirty_on_commit(session: Session) -> None:
            session.info.pop("_csv_dirty_tables", None)

        @event.listens_for(Session, "after_rollback")
        def _clear_dirty_on_rollback(session: Session) -> None:
            session.info.pop("_csv_dirty_tables", None)

        _LISTENERS_ATTACHED = True


def initialize_csv_backend(flask_app: Any, db: Any, csv_dir: str | Path) -> CsvStorageService:
    """Populate the in-memory working index from CSV files and register commit sync hooks."""
    storage = CsvStorageService(base_dir=csv_dir, metadata=db.metadata)

    with flask_app.app_context():
        # Ephemeral in-memory working index ONLY (never touches any DB file or remote server)
        db.create_all()

        total_loaded = 0
        with db.engine.begin() as conn:
            for table in storage.sorted_tables:
                records = storage.read_records(table.name)
                if records:
                    conn.execute(sa.insert(table), records)
                total_loaded += len(records)

        _ENGINE_STORAGES[db.engine] = storage
        _ensure_session_listeners()

        logger.info(
            "CSV storage backend initialized from '%s' (%d tables, %d records loaded into ephemeral index).",
            storage.base_dir,
            len(storage.sorted_tables),
            total_loaded,
        )

    flask_app.extensions["csv_storage"] = storage
    return storage
