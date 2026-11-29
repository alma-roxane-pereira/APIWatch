"""Tests for incident detection and lifecycle.

The three rules under test, each a judgment call rather than a fact:

- an incident opens only after a run of consecutive failures
- its start time is the first failure in the run, not the threshold crossing
- one success resolves it, and degraded counts as a success
"""

from datetime import datetime, timedelta, timezone

import pytest

from app import incidents
from app.models import (
    Endpoint,
    ErrorType,
    HealthStatus,
    Incident,
    IncidentStatus,
    MonitoringResult,
)
from app.monitoring import CheckOutcome, record_check

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def endpoint(db_session):
    item = Endpoint(name="Payment", url="https://api.example.com/pay")
    db_session.add(item)
    db_session.commit()
    return item


def add_result(
    db,
    endpoint_id: int,
    *,
    result: str,
    minutes_ago: int,
    status_code: int | None = 500,
    error_type: str | None = ErrorType.HTTP_SERVER_ERROR,
    response_time_ms: float = 200.0,
) -> MonitoringResult:
    """Insert a check result at a chosen time.

    Times are supplied rather than taken from the clock, because every rule
    here is about ordering and the tests must not depend on how fast they run.
    """
    record = MonitoringResult(
        endpoint_id=endpoint_id,
        status_code=status_code,
        response_time_ms=response_time_ms,
        result=result,
        error_type=error_type,
        checked_at=NOW - timedelta(minutes=minutes_ago),
    )
    db.add(record)
    db.commit()
    return record


def fail(db, endpoint, *, minutes_ago: int, **kwargs) -> Incident | None:
    """Record a failure and evaluate incident state, as record_check does."""
    add_result(db, endpoint.id, result=HealthStatus.FAILED, minutes_ago=minutes_ago, **kwargs)
    incident = incidents.open_or_update(db, endpoint, now=NOW)
    db.commit()
    return incident


def succeed(
    db, endpoint, *, minutes_ago: int, result: str = HealthStatus.OPERATIONAL
) -> Incident | None:
    add_result(
        db,
        endpoint.id,
        result=result,
        minutes_ago=minutes_ago,
        status_code=200,
        error_type=None,
    )
    recovered = NOW - timedelta(minutes=minutes_ago)
    incident = incidents.resolve(db, endpoint, recovered_at=recovered)
    db.commit()
    return incident


class TestOpening:
    def test_a_single_failure_does_not_open_an_incident(self, db_session, endpoint):
        """One failed check is usually a blip, not an outage.

        A dropped packet, a restart or a brief rate limit all produce one
        failure. Alerting on each would make the alerts worthless.
        """
        assert fail(db_session, endpoint, minutes_ago=1) is None
        assert db_session.query(Incident).count() == 0

    def test_two_failures_still_do_not_reach_the_threshold(
        self, db_session, endpoint
    ):
        fail(db_session, endpoint, minutes_ago=2)
        assert fail(db_session, endpoint, minutes_ago=1) is None
        assert db_session.query(Incident).count() == 0

    def test_the_third_consecutive_failure_opens_an_incident(
        self, db_session, endpoint
    ):
        fail(db_session, endpoint, minutes_ago=3)
        fail(db_session, endpoint, minutes_ago=2)
        incident = fail(db_session, endpoint, minutes_ago=1)

        assert incident is not None
        assert incident.status == IncidentStatus.OPEN
        assert incident.failure_count == 3
        assert incident.resolved_at is None
        assert incident.is_resolved is False

    def test_the_start_time_is_the_first_failure_not_the_threshold_crossing(
        self, db_session, endpoint
    ):
        """The outage began when the endpoint began failing.

        Recording the threshold crossing instead would understate every
        outage by roughly the threshold multiplied by the interval, which is
        the figure an incident exists to report.
        """
        fail(db_session, endpoint, minutes_ago=30)
        fail(db_session, endpoint, minutes_ago=20)
        incident = fail(db_session, endpoint, minutes_ago=10)

        assert incident.started_at == NOW - timedelta(minutes=30)
        assert incident.last_failure_at == NOW - timedelta(minutes=10)

    def test_further_failures_update_rather_than_open_another(
        self, db_session, endpoint
    ):
        """One unresolved incident per endpoint, however long the outage runs."""
        for minutes in (5, 4, 3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)

        assert db_session.query(Incident).count() == 1
        incident = db_session.query(Incident).one()
        assert incident.failure_count == 5
        assert incident.last_failure_at == NOW - timedelta(minutes=1)

    def test_a_broken_run_does_not_reach_the_threshold(self, db_session, endpoint):
        """Consecutive means consecutive.

        Two failures, a success, then one failure is not three in a row, and
        an endpoint recovering between failures is not in an outage.
        """
        fail(db_session, endpoint, minutes_ago=5)
        fail(db_session, endpoint, minutes_ago=4)
        succeed(db_session, endpoint, minutes_ago=3)
        assert fail(db_session, endpoint, minutes_ago=2) is None
        assert db_session.query(Incident).count() == 0

    def test_the_title_names_the_symptom(self, db_session, endpoint):
        for minutes in (3, 2, 1):
            fail(
                db_session,
                endpoint,
                minutes_ago=minutes,
                status_code=None,
                error_type=ErrorType.TIMEOUT,
            )

        incident = db_session.query(Incident).one()
        assert incident.error_type == ErrorType.TIMEOUT
        assert "Payment" in incident.title
        assert "timeout" in incident.title.lower()

    def test_the_dominant_error_type_is_recorded(self, db_session, endpoint):
        """An outage can change character as it progresses.

        Timeouts while a service is overloaded, then connection errors once
        it stops accepting connections. The most frequent category is the
        better single summary.
        """
        fail(db_session, endpoint, minutes_ago=5, status_code=None, error_type=ErrorType.TIMEOUT)
        fail(db_session, endpoint, minutes_ago=4, status_code=None, error_type=ErrorType.TIMEOUT)
        fail(
            db_session,
            endpoint,
            minutes_ago=3,
            status_code=None,
            error_type=ErrorType.CONNECTION_ERROR,
        )

        incident = db_session.query(Incident).one()
        assert incident.error_type == ErrorType.TIMEOUT

    def test_incidents_are_scoped_to_one_endpoint(self, db_session, endpoint):
        other = Endpoint(name="Other", url="https://other.example.com")
        db_session.add(other)
        db_session.commit()

        for minutes in (3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)
        fail(db_session, other, minutes_ago=1)

        assert db_session.query(Incident).count() == 1
        assert db_session.query(Incident).one().endpoint_id == endpoint.id


class TestResolution:
    def _open_one(self, db, endpoint) -> Incident:
        for minutes in (30, 25, 20):
            fail(db, endpoint, minutes_ago=minutes)
        return db.query(Incident).one()

    def test_a_success_resolves_the_incident(self, db_session, endpoint):
        self._open_one(db_session, endpoint)

        resolved = succeed(db_session, endpoint, minutes_ago=10)

        assert resolved is not None
        assert resolved.status == IncidentStatus.RESOLVED
        assert resolved.resolved_at == NOW - timedelta(minutes=10)
        assert resolved.is_resolved is True

    def test_the_duration_is_measured_from_the_first_failure_to_recovery(
        self, db_session, endpoint
    ):
        self._open_one(db_session, endpoint)
        resolved = succeed(db_session, endpoint, minutes_ago=10)

        # First failure 30 minutes ago, recovery 10 minutes ago.
        assert resolved.duration_seconds == 20 * 60

    def test_an_ongoing_incident_has_no_duration(self, db_session, endpoint):
        """A growing number would depend on when it was read."""
        incident = self._open_one(db_session, endpoint)
        assert incident.duration_seconds is None

    def test_a_degraded_check_resolves_an_incident(self, db_session, endpoint):
        """Degraded is a success here, as it is in the uptime figure.

        The endpoint answered correctly. An incident describes an endpoint
        that is not answering, so slowness alone must not hold one open.
        """
        self._open_one(db_session, endpoint)

        resolved = succeed(
            db_session, endpoint, minutes_ago=10, result=HealthStatus.DEGRADED
        )
        assert resolved is not None
        assert resolved.is_resolved is True

    def test_an_investigating_incident_still_resolves(self, db_session, endpoint):
        """Recovery is about the service, not about who was looking at it."""
        incident = self._open_one(db_session, endpoint)
        incidents.set_status(incident, IncidentStatus.INVESTIGATING)
        db_session.commit()

        resolved = succeed(db_session, endpoint, minutes_ago=10)
        assert resolved is not None
        assert resolved.status == IncidentStatus.RESOLVED

    def test_a_success_with_no_open_incident_does_nothing(
        self, db_session, endpoint
    ):
        assert succeed(db_session, endpoint, minutes_ago=1) is None
        assert db_session.query(Incident).count() == 0

    def test_a_resolved_incident_is_not_reopened_by_new_failures(
        self, db_session, endpoint
    ):
        """A second outage is a second incident.

        Reusing the resolved one would merge two separate outages and destroy
        the recorded duration of the first.
        """
        self._open_one(db_session, endpoint)
        succeed(db_session, endpoint, minutes_ago=15)

        for minutes in (10, 9, 8):
            fail(db_session, endpoint, minutes_ago=minutes)

        assert db_session.query(Incident).count() == 2

        incidents_list = db_session.query(Incident).order_by(Incident.started_at).all()
        assert incidents_list[0].is_resolved is True
        assert incidents_list[1].is_resolved is False
        # The first incident's duration is untouched by the second outage.
        assert incidents_list[0].duration_seconds == 15 * 60


class TestManualStatusChanges:
    def test_marking_as_investigating_leaves_it_unresolved(
        self, db_session, endpoint
    ):
        for minutes in (3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)
        incident = db_session.query(Incident).one()

        incidents.set_status(incident, IncidentStatus.INVESTIGATING, now=NOW)

        assert incident.status == IncidentStatus.INVESTIGATING
        assert incident.resolved_at is None
        assert incident.is_resolved is False

    def test_closing_by_hand_sets_the_recovery_time(self, db_session, endpoint):
        for minutes in (3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)
        incident = db_session.query(Incident).one()

        incidents.set_status(incident, IncidentStatus.RESOLVED, now=NOW)

        assert incident.resolved_at == NOW
        assert incident.duration_seconds is not None

    def test_reopening_clears_the_recovery_time(self, db_session, endpoint):
        """status and resolved_at must never disagree.

        A reopened incident that kept its old recovery time would appear in
        duration figures as an outage that had already ended.
        """
        for minutes in (3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)
        incident = db_session.query(Incident).one()

        incidents.set_status(incident, IncidentStatus.RESOLVED, now=NOW)
        incidents.set_status(incident, IncidentStatus.OPEN, now=NOW)

        assert incident.resolved_at is None
        assert incident.duration_seconds is None

    def test_a_recovery_cannot_precede_the_start(self, db_session, endpoint):
        """A negative outage duration is not a usable value.

        Found by a route test rather than by this one: a fixture pinned to a
        future instant made a hand-closed incident recover two hours before it
        began, and the duration came back as -7319 seconds. The same shape is
        reachable in production from a clock that steps backwards, so the
        start is enforced as the floor for the recovery time.
        """
        for minutes in (3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)
        incident = db_session.query(Incident).one()

        # A clock two hours behind the incident's recorded start.
        incidents.set_status(
            incident,
            IncidentStatus.RESOLVED,
            now=incident.started_at - timedelta(hours=2),
        )

        assert incident.resolved_at == incident.started_at
        assert incident.duration_seconds == 0

    def test_an_unknown_status_is_rejected(self, db_session, endpoint):
        for minutes in (3, 2, 1):
            fail(db_session, endpoint, minutes_ago=minutes)
        incident = db_session.query(Incident).one()

        with pytest.raises(ValueError, match="Unknown incident status"):
            incidents.set_status(incident, "mostly_fine")


class TestIntegrationWithRecordCheck:
    """Incident evaluation must happen on the path that records a check.

    These drive record_check rather than the incident functions directly, so
    they would fail if the wiring were removed while the unit tests above
    still passed.
    """

    def failing(self) -> CheckOutcome:
        return CheckOutcome(
            status_code=500,
            response_time_ms=200.0,
            result=HealthStatus.FAILED,
            error_type=ErrorType.HTTP_SERVER_ERROR,
            error_detail="HTTP 500 is not an expected status",
        )

    def passing(self) -> CheckOutcome:
        return CheckOutcome(
            status_code=200,
            response_time_ms=100.0,
            result=HealthStatus.OPERATIONAL,
        )

    def test_recording_failures_opens_an_incident(self, db_session, endpoint):
        for _ in range(3):
            record_check(db_session, endpoint, self.failing())

        incident = db_session.query(Incident).one()
        assert incident.failure_count == 3
        assert incident.status == IncidentStatus.OPEN

    def test_the_newest_check_is_visible_to_the_evaluation(
        self, db_session, endpoint
    ):
        """record_check flushes before evaluating.

        Without the flush the result just added would still be pending in the
        session and invisible to the query that counts the failure run, so the
        run would be one short and the threshold would be reached a check late.
        """
        record_check(db_session, endpoint, self.failing())
        record_check(db_session, endpoint, self.failing())
        assert db_session.query(Incident).count() == 0

        record_check(db_session, endpoint, self.failing())
        assert db_session.query(Incident).count() == 1

    def test_recording_a_success_resolves_the_incident(self, db_session, endpoint):
        for _ in range(3):
            record_check(db_session, endpoint, self.failing())
        record_check(db_session, endpoint, self.passing())

        incident = db_session.query(Incident).one()
        assert incident.is_resolved is True
        assert incident.status == IncidentStatus.RESOLVED

    def test_deleting_an_endpoint_removes_its_incidents(self, db_session, endpoint):
        """An incident describing a deleted endpoint has no meaning."""
        for _ in range(3):
            record_check(db_session, endpoint, self.failing())
        assert db_session.query(Incident).count() == 1

        db_session.delete(endpoint)
        db_session.commit()

        assert db_session.query(Incident).count() == 0
