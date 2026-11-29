"""Tests for the scheduling pass.

These verify which endpoints a pass selects and that one endpoint cannot
affect another, which are the properties that keep the monitor running
unattended.
"""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import scheduler as scheduler_module
from app.db import Base
from app.models import Endpoint, HealthStatus, MonitoringResult, utcnow
from app.scheduler import create_scheduler, run_due_checks


@pytest.fixture
def engine_bound_scheduler(tmp_path, monkeypatch):
    """Point the scheduler's session factory at a temporary database file.

    A file-backed database is used here rather than the shared in-memory one.
    A monitoring pass checks endpoints concurrently across worker threads, and
    the in-memory fixture pins a single connection with StaticPool, so several
    threads would share one connection and corrupt each other's transaction
    state. A file-backed engine hands each connection out of a real pool, which
    is how the application behaves in production.

    The scheduler builds its own sessions rather than receiving one, because it
    runs outside any request, so redirecting its factory is how a test isolates
    it.
    """
    engine = create_engine(
        f"sqlite:///{tmp_path / 'scheduler-test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(scheduler_module, "SessionLocal", factory)
    return factory


@pytest.fixture
def mock_transport(monkeypatch):
    """Replace the scheduler's HTTP client with a mock transport."""

    def install(handler):
        def build():
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        monkeypatch.setattr(scheduler_module, "build_client", build)

    return install


def add_endpoint(factory, **overrides):
    values = {
        "name": "Example",
        "url": "https://api.example.com/status",
        "interval_seconds": 300,
        "expected_status_codes": [200],
        "is_active": True,
        "next_check_at": utcnow() - timedelta(seconds=1),
    }
    values.update(overrides)

    with factory() as db:
        endpoint = Endpoint(**values)
        db.add(endpoint)
        db.commit()
        return endpoint.id


class TestSelection:
    @pytest.mark.anyio
    async def test_due_endpoint_is_checked(
        self, engine_bound_scheduler, mock_transport
    ):
        mock_transport(lambda request: httpx.Response(200))
        endpoint_id = add_endpoint(engine_bound_scheduler)

        assert await run_due_checks() == 1

        with engine_bound_scheduler() as db:
            results = db.query(MonitoringResult).all()
            assert len(results) == 1
            assert results[0].endpoint_id == endpoint_id
            assert results[0].result == HealthStatus.OPERATIONAL

    @pytest.mark.anyio
    async def test_endpoint_not_yet_due_is_skipped(
        self, engine_bound_scheduler, mock_transport
    ):
        mock_transport(lambda request: httpx.Response(200))
        add_endpoint(
            engine_bound_scheduler, next_check_at=utcnow() + timedelta(hours=1)
        )

        assert await run_due_checks() == 0
        with engine_bound_scheduler() as db:
            assert db.query(MonitoringResult).count() == 0

    @pytest.mark.anyio
    async def test_inactive_endpoint_is_skipped(
        self, engine_bound_scheduler, mock_transport
    ):
        """Disabling monitoring must actually stop the requests."""
        mock_transport(lambda request: httpx.Response(200))
        add_endpoint(engine_bound_scheduler, is_active=False)

        assert await run_due_checks() == 0

    @pytest.mark.anyio
    async def test_a_checked_endpoint_is_not_rechecked_immediately(
        self, engine_bound_scheduler, mock_transport
    ):
        """The schedule must advance, or every pass would recheck everything."""
        mock_transport(lambda request: httpx.Response(200))
        add_endpoint(engine_bound_scheduler, interval_seconds=300)

        assert await run_due_checks() == 1
        assert await run_due_checks() == 0

        with engine_bound_scheduler() as db:
            assert db.query(MonitoringResult).count() == 1

    @pytest.mark.anyio
    async def test_pass_with_nothing_due_does_no_work(
        self, engine_bound_scheduler, mock_transport
    ):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200)

        mock_transport(handler)
        assert await run_due_checks() == 0
        assert requests == []


class TestIsolation:
    @pytest.mark.anyio
    async def test_one_failing_endpoint_does_not_stop_the_others(
        self, engine_bound_scheduler, mock_transport
    ):
        """The property the monitor depends on to run unattended.

        One endpoint raising must not prevent the rest of the pass from being
        checked and recorded.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            if "broken" in str(request.url):
                raise httpx.ConnectError("Connection refused", request=request)
            return httpx.Response(200)

        mock_transport(handler)
        add_endpoint(
            engine_bound_scheduler,
            name="Broken",
            url="https://broken.example.com/status",
        )
        add_endpoint(
            engine_bound_scheduler, name="Healthy", url="https://ok.example.com/s"
        )
        add_endpoint(
            engine_bound_scheduler, name="Also healthy", url="https://ok2.example.com/s"
        )

        assert await run_due_checks() == 3

        with engine_bound_scheduler() as db:
            results = db.query(MonitoringResult).all()
            assert len(results) == 3

            by_result = sorted(item.result for item in results)
            assert by_result == [
                HealthStatus.FAILED,
                HealthStatus.OPERATIONAL,
                HealthStatus.OPERATIONAL,
            ]

    @pytest.mark.anyio
    async def test_endpoint_deleted_during_a_pass_is_handled(
        self, engine_bound_scheduler, mock_transport
    ):
        """A result cannot be attached to an endpoint that no longer exists.

        The endpoint is deleted while its request is in flight, which is why
        the outcome is persisted against a freshly loaded endpoint rather than
        the instance the check was started with.
        """
        endpoint_id = add_endpoint(engine_bound_scheduler)

        def handler(request: httpx.Request) -> httpx.Response:
            with engine_bound_scheduler() as db:
                endpoint = db.get(Endpoint, endpoint_id)
                db.delete(endpoint)
                db.commit()
            return httpx.Response(200)

        mock_transport(handler)

        # The pass must complete rather than raise.
        assert await run_due_checks() == 1

        with engine_bound_scheduler() as db:
            assert db.query(MonitoringResult).count() == 0


class TestSchedulerConfiguration:
    def test_job_is_configured_against_overlapping_passes(self):
        """max_instances=1 is what prevents a slow pass overlapping the next.

        Without it, a pass that takes longer than the tick interval would run
        concurrently with the following one and check the same endpoint twice.
        """
        # create_scheduler builds the scheduler without starting it, so there
        # is nothing to shut down here. The job is registered tentatively and
        # is still inspectable.
        scheduler = create_scheduler()
        assert not scheduler.running

        job = scheduler.get_job("monitor_due_endpoints")
        assert job is not None
        assert job.max_instances == 1
        assert job.coalesce is True
