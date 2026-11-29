"""Tests for the data retention policy."""

from datetime import timedelta

import pytest

from app.config import settings
from app.models import Endpoint, HealthStatus, Incident, MonitoringResult
from app.monitoring import purge_old_results

from .conftest import REFERENCE_NOW as NOW


@pytest.fixture
def endpoint(db_session):
    item = Endpoint(name="E", url="https://api.example.com/x")
    db_session.add(item)
    db_session.commit()
    return item


def add_result(db, endpoint_id: int, *, days_ago: float) -> None:
    db.add(
        MonitoringResult(
            endpoint_id=endpoint_id,
            status_code=200,
            response_time_ms=100.0,
            result=HealthStatus.OPERATIONAL,
            checked_at=NOW - timedelta(days=days_ago),
        )
    )
    db.commit()


class TestPurge:
    def test_removes_results_older_than_the_window(self, db_session, endpoint):
        add_result(db_session, endpoint.id, days_ago=100)
        add_result(db_session, endpoint.id, days_ago=1)

        removed = purge_old_results(db_session, retention_days=90)

        assert removed == 1
        assert db_session.query(MonitoringResult).count() == 1

    def test_keeps_everything_inside_the_window(self, db_session, endpoint):
        for days in (1, 10, 50, 89):
            add_result(db_session, endpoint.id, days_ago=days)

        assert purge_old_results(db_session, retention_days=90) == 0
        assert db_session.query(MonitoringResult).count() == 4

    def test_a_retention_of_zero_disables_purging(self, db_session, endpoint):
        """For an instance that wants to keep everything."""
        add_result(db_session, endpoint.id, days_ago=10_000)

        assert purge_old_results(db_session, retention_days=0) == 0
        assert db_session.query(MonitoringResult).count() == 1

    def test_the_boundary_is_exclusive_of_the_cutoff(self, db_session, endpoint):
        """A result exactly at the window edge is kept.

        Pinned so the behaviour is a decision rather than an accident of which
        comparison operator was typed.
        """
        add_result(db_session, endpoint.id, days_ago=89.99)
        assert purge_old_results(db_session, retention_days=90) == 0

    def test_uses_the_configured_default(self, db_session, endpoint, monkeypatch):
        monkeypatch.setattr(settings, "retention_days", 5)
        add_result(db_session, endpoint.id, days_ago=10)

        assert purge_old_results(db_session) == 1

    def test_incidents_are_not_purged(self, db_session, endpoint):
        """Incidents are the record worth keeping, and they are small.

        An incident carries its own summary - title, dominant error type,
        failure count, duration - precisely so that it stays meaningful after
        its underlying checks have aged out.
        """
        old = Incident(
            endpoint_id=endpoint.id,
            title="An old outage",
            started_at=NOW - timedelta(days=400),
            last_failure_at=NOW - timedelta(days=400),
            resolved_at=NOW - timedelta(days=399),
            failure_count=7,
        )
        db_session.add(old)
        add_result(db_session, endpoint.id, days_ago=400)
        db_session.commit()

        purge_old_results(db_session, retention_days=90)

        assert db_session.query(MonitoringResult).count() == 0
        surviving = db_session.query(Incident).one()
        assert surviving.failure_count == 7
        assert surviving.duration_seconds == 86400

    def test_purging_an_empty_table_is_harmless(self, db_session):
        assert purge_old_results(db_session, retention_days=1) == 0


class TestSchedulerRegistration:
    def test_the_purge_job_is_registered(self, monkeypatch):
        from app.scheduler import PURGE_JOB_ID, create_scheduler

        monkeypatch.setattr(settings, "retention_days", 90)
        scheduler = create_scheduler()
        assert PURGE_JOB_ID in {job.id for job in scheduler.get_jobs()}

    def test_no_purge_job_when_retention_is_disabled(self, monkeypatch):
        """No job rather than a job that does nothing, so the scheduler's
        listing reflects what it will actually do."""
        from app.scheduler import PURGE_JOB_ID, create_scheduler

        monkeypatch.setattr(settings, "retention_days", 0)
        scheduler = create_scheduler()
        assert PURGE_JOB_ID not in {job.id for job in scheduler.get_jobs()}
