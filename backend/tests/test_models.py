"""Tests for the database layer."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import Endpoint, utcnow


@pytest.fixture
def session_factory():
    """A session factory bound to a fresh in-memory database.

    A StaticPool is used so that every session in a test shares one in-memory
    database; without it each connection would see an empty schema.
    """
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def test_timestamps_are_utc_aware_after_a_real_database_read(session_factory):
    """Timestamps must survive the round trip through storage as UTC-aware.

    The row is read in a second session so the value comes from the database
    rather than the first session's identity map. Reading it back through the
    same session would return the original Python object and pass even if
    storage dropped the offset.
    """
    writer = session_factory()
    writer.add(Endpoint(name="Example", url="https://example.com"))
    writer.commit()
    writer.close()

    reader = session_factory()
    stored = reader.query(Endpoint).one()

    assert stored.created_at.tzinfo is not None
    assert stored.created_at.utcoffset().total_seconds() == 0
    assert stored.next_check_at.tzinfo is not None

    # The comparison the monitoring scheduler performs on every pass.
    assert stored.next_check_at <= datetime.now(timezone.utc)
    reader.close()


def test_storing_a_naive_datetime_is_rejected(session_factory):
    """A naive timestamp must fail loudly rather than be stored ambiguously.

    SQLAlchemy wraps an error raised inside a column's bind processor in
    StatementError, so that is what reaches the caller rather than the
    ValueError itself.
    """
    session = session_factory()
    session.add(
        Endpoint(
            name="Example",
            url="https://example.com",
            next_check_at=datetime(2026, 1, 1, 12, 0, 0),
        )
    )

    with pytest.raises(StatementError, match="naive datetime"):
        session.commit()
    session.close()


def test_expected_status_codes_default_is_not_shared_between_rows(session_factory):
    """Each row must get its own list, not one shared mutable default."""
    session = session_factory()
    first = Endpoint(name="First", url="https://a.example")
    second = Endpoint(name="Second", url="https://b.example")
    session.add_all([first, second])
    session.commit()

    first.expected_status_codes.append(404)
    session.commit()

    assert first.expected_status_codes == [200, 404]
    assert second.expected_status_codes == [200]
    session.close()


def test_utcnow_returns_an_aware_datetime():
    assert utcnow().tzinfo is not None
