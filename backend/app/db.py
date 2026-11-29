"""Database engine, session factory and declarative base.

Everything that touches the database connection lives here so that the rest of
the application imports a session instead of building one.
"""

from collections.abc import Generator
from datetime import datetime, timezone

from sqlalchemy import DateTime, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

DATABASE_URL = "sqlite:///./apiwatch.db"

# check_same_thread=False is required because the monitoring scheduler runs on a
# different thread from the request handlers, and SQLite's driver otherwise
# refuses to reuse a connection across threads. This argument is specific to
# SQLite and must be removed when moving to PostgreSQL.
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
)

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
