"""
Database Configuration and Session Management

Provides async SQLAlchemy engine, session factory, and database utilities.
"""

import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session
from sqlalchemy.sql.elements import TextClause

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_WRITES_KEY = "_has_writes"
_SQL_COMMENTS_RE = re.compile(r"(?:/\*.*?\*/|--[^\n]*)", re.DOTALL)
_WRITE_SQL_START_RE = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|MERGE|UPSERT|CREATE|ALTER|DROP|TRUNCATE|VACUUM|REINDEX|CLUSTER|GRANT|REVOKE|CALL|DO)\b",
    re.IGNORECASE,
)
_WITH_WRITE_SQL_RE = re.compile(r"^\s*WITH\b.*?\b(?:INSERT|UPDATE|DELETE|MERGE)\b", re.IGNORECASE | re.DOTALL)


def _is_write_text(sql: str) -> bool:
    cleaned = _SQL_COMMENTS_RE.sub(" ", sql)
    return bool(_WRITE_SQL_START_RE.match(cleaned) or _WITH_WRITE_SQL_RE.match(cleaned))


class _TrackedSyncSession(Session):
    """Sync session backing ``AsyncSession`` that tracks whether any DML write occurred."""


class _TrackedAsyncSession(AsyncSession):
    """AsyncSession whose sync core tracks ORM and Core DML writes per transaction."""

    sync_session_class = _TrackedSyncSession


@event.listens_for(_TrackedSyncSession, "before_flush")
def _mark_orm_flush_writes(session: Session, _flush_context, _instances) -> None:
    if session.new or session.deleted or any(session.is_modified(obj) for obj in session.dirty):
        session.info[_WRITES_KEY] = True


@event.listens_for(_TrackedSyncSession, "do_orm_execute")
def _mark_execute_writes(orm_execute_state) -> None:
    if orm_execute_state.is_insert or orm_execute_state.is_update or orm_execute_state.is_delete:
        orm_execute_state.session.info[_WRITES_KEY] = True
    elif isinstance(orm_execute_state.statement, TextClause) and _is_write_text(orm_execute_state.statement.text):
        orm_execute_state.session.info[_WRITES_KEY] = True


@event.listens_for(_TrackedSyncSession, "after_transaction_end")
def _reset_writes_after_tx(session: Session, _transaction) -> None:
    if not session.in_transaction():
        session.info[_WRITES_KEY] = False


def _session_has_writes(session: AsyncSession) -> bool:
    sync = session.sync_session
    return bool(
        sync.info.get(_WRITES_KEY)
        or sync.new
        or sync.deleted
        or any(sync.is_modified(obj) for obj in sync.dirty)
    )


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


# Global engine and session factory
_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _get_engine() -> AsyncEngine:
    """Get or create the database engine."""
    global _engine

    if _engine is None:
        settings = get_settings()
        is_sqlite = "sqlite" in settings.database_url

        # Ensure data directory exists for SQLite
        if is_sqlite:
            db_path = settings.database_url.split("///")[-1]
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        _engine = create_async_engine(
            settings.database_url,
            echo=settings.debug,
            future=True,
            **({"pool_pre_ping": True} if not is_sqlite else {}),
            # SQLite-specific settings
            connect_args={"check_same_thread": False} if is_sqlite else {},
        )
        if is_sqlite:
            @event.listens_for(_engine.sync_engine, "connect")
            def sqlite_pragmas(connection, _record):
                cursor = connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
        logger.info("database_engine_created", url=settings.database_url.split("@")[-1])

    return _engine


def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Get or create the session factory."""
    global _session_factory

    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=_get_engine(),
            class_=_TrackedAsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )

    return _session_factory


async def init_db() -> None:
    """Check connectivity; Alembic owns schema changes."""
    async with _get_engine().connect() as connection:
        await connection.execute(text("SELECT 1"))
    logger.info("database_initialized")


async def close_db() -> None:
    """
    Close database connections.

    Should be called on application shutdown.
    """
    global _engine, _session_factory

    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        logger.info("database_connections_closed")


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Dependency that provides a database session.

    Usage in FastAPI:
        @app.get("/items")
        async def get_items(db: AsyncSession = Depends(get_db)):
            ...
    """
    async with get_db_session() as session:
        yield session


@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Context manager for getting a database session.

    Usage:
        async with get_db_session() as session:
            result = await session.execute(query)
    """
    session_factory = _get_session_factory()
    async with session_factory() as session:
        try:
            yield session
            if _session_has_writes(session):
                await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
