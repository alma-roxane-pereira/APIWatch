"""Shared test fixtures."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app


@pytest.fixture
def client():
    """A TestClient backed by a fresh in-memory database.

    The get_db dependency is overridden rather than the module-level engine
    reassigned, so tests never touch the development database file and each
    test starts from an empty schema.

    StaticPool keeps every connection pointed at the same in-memory database;
    without it, each new connection would get its own empty one.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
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
