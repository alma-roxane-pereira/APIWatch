"""Shared test fixtures."""

import socket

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

from app import url_policy  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import utcnow  # noqa: E402


# An address in public space, used as the default for any hostname a test
# does not map explicitly.
PUBLIC_ADDRESS = "93.184.216.34"


class FakeResolver:
    """Stand-in for DNS resolution during tests.

    No test may perform real DNS lookups. A suite that resolves real names is
    slow, fails when the network does, and would make the URL policy tests
    depend on what public DNS happens to return today.

    By default every hostname resolves to one public address, so ordinary
    tests are unaffected. A test that cares maps a name explicitly.
    """

    def __init__(self) -> None:
        self.mapping: dict[str, list[str]] = {}
        self.unresolvable: set[str] = set()

    def map(self, host: str, *addresses: str) -> None:
        self.mapping[host.lower()] = list(addresses)

    def fail(self, host: str) -> None:
        self.unresolvable.add(host.lower())

    def getaddrinfo(self, host, port, *args, **kwargs):
        key = (host or "").lower()
        if key in self.unresolvable:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        addresses = self.mapping.get(key, [PUBLIC_ADDRESS])
        results = []
        for address in addresses:
            family = (
                socket.AF_INET6 if ":" in address else socket.AF_INET
            )
            sockaddr = (
                (address, port, 0, 0) if family == socket.AF_INET6
                else (address, port)
            )
            results.append(
                (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)
            )
        return results


# A single reference instant for tests that need to place events in time.
#
# Anchored to the real clock rather than frozen to a literal, and this matters.
# A frozen constant is only safe when every code path under test compares the
# fixture's own timestamps with each other. The moment one of them reads the
# real clock - a manual status change, a query window ending at "now" - a
# frozen value set in the future makes recovery precede failure and makes
# seeded rows fall outside their own window. That produced BUG-009 and then
# three more failures in the diagnosis tests, so the anchor lives here once
# instead of being re-derived per file.
#
# Events are placed at negative offsets from this, so everything a test seeds
# is in the past, which is where real monitoring data always is.
REFERENCE_NOW = utcnow()


@pytest.fixture(autouse=True)
def resolver(monkeypatch):
    """Replace DNS resolution for every test. Autouse, so none can escape it."""
    fake = FakeResolver()
    monkeypatch.setattr(url_policy.socket, "getaddrinfo", fake.getaddrinfo)
    return fake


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
