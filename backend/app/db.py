"""Database engine, session factory and declarative base.

Everything that touches the database connection lives here so that the rest of
the application imports a session instead of building one.
"""

from collections.abc import Generator
from datetime import datetime, timezone

from sqlalchemy import DateTime, create_engine, event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

from .config import settings

# Read from settings rather than declared here.
#
# This module previously held its own literal, which meant DATABASE_URL in the
# environment was silently ignored: the setting existed, was documented, and
# did nothing. The documented route to PostgreSQL would not have worked.
DATABASE_URL = settings.database_url


def configure_sqlite(target: Engine) -> Engine:
    """Enable foreign key enforcement on every connection of an engine.

    SQLite ships with foreign key constraints disabled, and the setting is per
    connection rather than per database, so it must be applied as each
    connection is opened rather than once at startup.

    This is not cosmetic. Endpoint.results is declared with
    passive_deletes=True, which leaves child rows to the database's ON DELETE
    CASCADE instead of loading and deleting them in Python. Without the pragma
    SQLite silently ignores that clause, so deleting an endpoint left its
    whole monitoring history behind as rows referring to an endpoint that no
    longer existed.

    PostgreSQL enforces foreign keys unconditionally, so this is a no-op
    there.

    Returns the engine, so it can wrap a create_engine call directly. A test
    applies this same function to its own engine rather than registering an
    equivalent listener, so that removing the call here makes those tests
    fail.
    """

    @event.listens_for(target, "connect")
    def _set_pragma(dbapi_connection: object, _record: object) -> None:
        if target.dialect.name != "sqlite":
            return
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return target


def foreign_keys_enforced(connection: Connection) -> bool:
    """Report whether foreign keys are enforced on this connection.

    Exposed so a test can assert the guarantee on the application's own engine
    rather than on one a fixture built, which is how the missing pragma went
    unnoticed.
    """
    if connection.engine.dialect.name != "sqlite":
        return True
    return bool(connection.exec_driver_sql("PRAGMA foreign_keys").scalar())


def build_engine(url: str) -> Engine:
    """Create the engine, applying only the options the backend needs.

    check_same_thread=False is required for SQLite because the monitoring
    scheduler runs on a different thread from the request handlers and the
    driver otherwise refuses to reuse a connection across threads. It is a
    SQLite-only argument: passing it to PostgreSQL raises a TypeError, which
    is why it is applied conditionally rather than unconditionally with a
    comment saying to remove it later.
    """
    if url.startswith("sqlite"):
        return configure_sqlite(
            create_engine(url, connect_args={"check_same_thread": False})
        )

    # PostgreSQL enforces foreign keys unconditionally, so no pragma is
    # needed, and pre_ping recovers a connection the server has closed.
    return create_engine(url, pool_pre_ping=True)


engine = build_engine(DATABASE_URL)

# autoflush=False keeps SQLAlchemy from writing pending changes implicitly
# whenever a query runs; writes should happen where commit() is called.
# expire_on_commit=False keeps attributes readable after a commit, so a route
# can still serialise an object once its session has closed.
SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
)


class UtcDateTime(TypeDecorator):
    """A timestamp column that is always timezone-aware UTC in Python.

    SQLite has no timestamp type and stores datetimes as strings without an
    offset, so a value written as UTC-aware is read back naive. Comparing a
    naive datetime to an aware one raises TypeError, and the monitoring
    scheduler compares timestamps on every pass, so the inconsistency is
    removed at the column rather than handled at each call site.

    Writing rejects naive values outright instead of guessing their zone, and
    reading attaches UTC to values that come back without an offset.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: object
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError(
                "Refusing to store a naive datetime; pass a timezone-aware "
                "value such as the one returned by models.utcnow()."
            )
        return value.astimezone(timezone.utc)

    def process_result_value(
        self, value: datetime | None, dialect: object
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base that all table classes inherit from."""


def get_db() -> Generator[Session, None, None]:
    """Yield a database session for the lifetime of one request.

    Used as a FastAPI dependency. The session is closed in a finally block so
    the connection returns to the pool even when the request raises.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
