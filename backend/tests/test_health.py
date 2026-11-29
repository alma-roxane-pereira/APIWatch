"""Tests for health classification.

classify_result decides what a single monitoring check means. It is pure
logic: no HTTP, no database, no clock. That is deliberate, because the rule it
encodes is the one most likely to need changing later, and pure functions are
cheap to test.
"""

from app.health import classify_result
from app.models import HealthStatus


def test_expected_status_within_threshold_is_operational():
    """The ordinary healthy case."""
    result = classify_result(
        status_code=200,
        response_time_ms=120,
        expected_status_codes=[200],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.OPERATIONAL


def test_expected_status_above_threshold_is_degraded():
    """A correct response that took too long is degraded, not failed.

    The endpoint is working; it is working badly. Those need different
    treatment, which is why there are four statuses and not two.
    """
    result = classify_result(
        status_code=200,
        response_time_ms=2800,
        expected_status_codes=[200],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.DEGRADED


def test_unexpected_status_is_failed():
    """A 500 where a 200 was expected is a failure."""
    result = classify_result(
        status_code=500,
        response_time_ms=1200,
        expected_status_codes=[200],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.FAILED


def test_configured_404_is_operational():
    """What counts as healthy is configuration, not a fixed rule.

    Some endpoints correctly answer 404. If the owner configured 404 as
    expected, a 404 is a healthy response.
    """
    result = classify_result(
        status_code=404,
        response_time_ms=90,
        expected_status_codes=[404],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.OPERATIONAL


def test_any_of_several_expected_codes_is_operational():
    """expected_status_codes is a list, and any member of it is acceptable."""
    for code in (200, 201, 204):
        result = classify_result(
            status_code=code,
            response_time_ms=100,
            expected_status_codes=[200, 201, 204],
            latency_threshold_ms=1000,
        )
        assert result == HealthStatus.OPERATIONAL


def test_missing_status_code_is_failed():
    """No status code means the response never arrived.

    A timeout, a DNS failure or a refused connection produces no HTTP status
    at all. The caller passes None, and no threshold comparison applies.
    """
    result = classify_result(
        status_code=None,
        response_time_ms=10_000,
        expected_status_codes=[200],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.FAILED


def test_unexpected_status_is_failed_even_when_fast():
    """Correctness is checked before speed.

    A fast 500 is still a failure, so the status check must come first.
    """
    result = classify_result(
        status_code=503,
        response_time_ms=5,
        expected_status_codes=[200],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.FAILED


def test_response_time_exactly_at_threshold_is_operational():
    """The threshold is the highest acceptable value, not the first bad one.

    This pins down the boundary so the comparison cannot drift between > and
    >= unnoticed.
    """
    result = classify_result(
        status_code=200,
        response_time_ms=1000,
        expected_status_codes=[200],
        latency_threshold_ms=1000,
    )
    assert result == HealthStatus.OPERATIONAL


class TestHealthReportsTheAlertBacklog:
    """A webhook that stopped working must not look like a quiet week.

    This is the only outward signal that alerting itself is broken, so it is
    worth a test rather than trusting that the field is there.
    """

    def test_reports_alerting_disabled_by_default(self, anonymous_client):
        body = anonymous_client.get("/api/health").json()
        assert body["alerts"] == {"enabled": False}

    def test_reports_the_backlog_when_enabled(
        self, anonymous_client, db_session, monkeypatch
    ):
        from app import alerting
        from app.config import settings
        from app.models import Endpoint, Incident
        from datetime import timedelta
        from .conftest import REFERENCE_NOW as NOW

        monkeypatch.setattr(settings, "alerts_enabled", True)
        monkeypatch.setattr(settings, "alert_webhook_url", "https://hooks.example.com/x")

        endpoint = Endpoint(name="E", url="https://api.example.com/x")
        db_session.add(endpoint)
        db_session.commit()
        incident = Incident(
            endpoint_id=endpoint.id,
            title="t",
            started_at=NOW - timedelta(minutes=2),
            last_failure_at=NOW,
            failure_count=3,
        )
        db_session.add(incident)
        db_session.commit()

        from app.models import AlertEvent

        for _ in range(2):
            alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        body = anonymous_client.get("/api/health").json()
        assert body["alerts"]["enabled"] is True
        assert body["alerts"]["undelivered"] == 2

    def test_still_reveals_nothing_about_the_monitored_endpoints(
        self, anonymous_client, monkeypatch
    ):
        """The route is unauthenticated; the backlog is a count, not a list."""
        from app.config import settings

        monkeypatch.setattr(settings, "alerts_enabled", True)
        monkeypatch.setattr(settings, "alert_webhook_url", "https://hooks.example.com/x")

        text = anonymous_client.get("/api/health").text.lower()
        for leak in ("endpoint", "incident", "http", "error"):
            assert leak not in text
