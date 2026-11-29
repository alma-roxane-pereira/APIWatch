"""Shared test fixtures."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings

# Disabled before the app is imported anywhere else, so no test starts a
# background scheduler. Monitoring passes are invoked explicitly in the tests
# that exercise them.
settings.scheduler_enabled = False

from app.db import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture
def anyio_backend():
    """Run async tests on asyncio only.

    anyio's plugin would otherwise parameterise every async test across every
    installed backend, including trio, which this project does not use.
    """
    return "asyncio"


@pytest.fixture
def in_memory_engine():
    """A SQLAlchemy engine backed by a fresh in-memory database.

    StaticPool keeps every connection pointed at the same in-memory database;
    without it each new connection would get its own empty one.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # Required for ON DELETE CASCADE to be honoured: SQLite ignores foreign
    # key constraints unless they are enabled per connection.
    event.listen(
        engine,
        "connect",
        lambda conn, record: conn.execute("PRAGMA foreign_keys=ON"),
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def db_session(in_memory_engine):
    """A session for tests that exercise the database directly."""
    factory = sessionmaker(
        bind=in_memory_engine, autoflush=False, expire_on_commit=False
    )
    session = factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(in_memory_engine):
    """A TestClient backed by a fresh in-memory database.

    The get_db dependency is overridden rather than the module-level engine
    reassigned, so tests never touch the development database file and each
    test starts from an empty schema.
    """
    TestingSession = sessionmaker(
        bind=in_memory_engine, autoflush=False, expire_on_commit=False
    )

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def valid_payload():
    """A registration payload that passes validation."""
    return {
        "name": "Payment Service",
        "url": "https://example.com/api/payment",
        "method": "POST",
        "timeout_seconds": 10,
        "interval_seconds": 300,
        "expected_status_codes": [200, 201],
        "latency_threshold_ms": 1000,
        "is_active": True,
    }
