"""Tests for the monitoring engine.

Every test here drives perform_check through httpx.MockTransport rather than a
real server. That keeps the suite deterministic and offline: a test that
depends on an external host fails when the network is slow, which trains
developers to ignore failing tests.
"""

import ssl

import httpx
import pytest

from app.models import Endpoint, ErrorType, HealthStatus
from app.monitoring import CheckOutcome, perform_check, record_check, sanitize_url


def make_endpoint(**overrides) -> Endpoint:
    """An unsaved endpoint with sensible defaults for checking.

    Column defaults are applied by the database on insert, so an in-memory
    instance needs them set explicitly.
    """
    values = {
        "id": 1,
        "name": "Example",
        "url": "https://api.example.com/v1/status",
        "method": "GET",
        "headers": None,
        "request_body": None,
        "timeout_seconds": 10,
        "interval_seconds": 300,
        "expected_status_codes": [200],
        "latency_threshold_ms": 1000,
        "is_active": True,
    }
    values.update(overrides)
    return Endpoint(**values)


def client_returning(handler) -> httpx.AsyncClient:
    """An AsyncClient whose requests are served by the given handler."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestSuccessfulChecks:
    @pytest.mark.anyio
    async def test_expected_status_is_operational(self):
        async with client_returning(
            lambda request: httpx.Response(200, text="ok")
        ) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.result == HealthStatus.OPERATIONAL
        assert outcome.status_code == 200
        assert outcome.error_type is None
        assert outcome.error_detail is None
        assert outcome.response_time_ms >= 0

    @pytest.mark.anyio
    async def test_configured_404_is_operational(self):
        """An endpoint that correctly answers 404 is healthy when configured."""
        async with client_returning(
            lambda request: httpx.Response(404)
        ) as client:
            outcome = await perform_check(
                client, make_endpoint(expected_status_codes=[404])
            )

        assert outcome.result == HealthStatus.OPERATIONAL
        assert outcome.error_type is None

    @pytest.mark.anyio
    async def test_request_uses_configured_method_headers_and_body(self):
        """The stored configuration must actually shape the outgoing request."""
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            seen["body"] = request.content
            return httpx.Response(200)

        endpoint = make_endpoint(
            method="POST",
            headers={"Authorization": "Bearer TOKEN"},
            request_body='{"ping": true}',
        )

        async with client_returning(handler) as client:
            outcome = await perform_check(client, endpoint)

        assert outcome.result == HealthStatus.OPERATIONAL
        assert seen["method"] == "POST"
        assert seen["url"] == "https://api.example.com/v1/status"
        assert seen["auth"] == "Bearer TOKEN"
        assert seen["body"] == b'{"ping": true}'


class TestFailedChecks:
    @pytest.mark.anyio
    async def test_server_error_is_failed_with_server_error_type(self):
        async with client_returning(
            lambda request: httpx.Response(500)
        ) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.result == HealthStatus.FAILED
        assert outcome.status_code == 500
        assert outcome.error_type == ErrorType.HTTP_SERVER_ERROR

    @pytest.mark.anyio
    async def test_client_error_is_failed_with_client_error_type(self):
        """A 4xx and a 5xx are both failures but need different investigation.

        A 401 points at the monitor's own credentials; a 500 points at the
        monitored service. Collapsing them would discard that distinction.
        """
        async with client_returning(
            lambda request: httpx.Response(401)
        ) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.result == HealthStatus.FAILED
        assert outcome.error_type == ErrorType.HTTP_CLIENT_ERROR

    @pytest.mark.anyio
    async def test_redirects_are_not_followed(self):
        """A redirect must be reported, not followed.

        Following one would send the monitor to a destination that was never
        validated, which is the core of the server-side request forgery risk.
        """
        requested = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/"})

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert len(requested) == 1
        assert outcome.status_code == 302
        assert outcome.result == HealthStatus.FAILED
        assert outcome.error_type == ErrorType.UNEXPECTED_STATUS

    @pytest.mark.anyio
    async def test_expected_redirect_is_operational(self):
        """An endpoint may legitimately declare a redirect as expected."""
        async with client_returning(
            lambda request: httpx.Response(301, headers={"Location": "/new"})
        ) as client:
            outcome = await perform_check(
                client, make_endpoint(expected_status_codes=[301])
            )

        assert outcome.result == HealthStatus.OPERATIONAL


class TestDegradedChecks:
    @pytest.mark.anyio
    async def test_slow_success_is_degraded(self):
        """A correct but slow response is degraded, not failed."""
        async with client_returning(
            lambda request: httpx.Response(200)
        ) as client:
            # A zero threshold makes any measurable duration exceed it, which
            # avoids making the test wait on a real delay.
            outcome = await perform_check(
                client, make_endpoint(latency_threshold_ms=0)
            )

        assert outcome.result == HealthStatus.DEGRADED
        assert outcome.status_code == 200
        # Degradation is not an error: there is nothing to diagnose, only a
        # trend to investigate.
        assert outcome.error_type is None


class TestTransportFailures:
    """Failures that produce no HTTP response at all."""

    @pytest.mark.anyio
    async def test_timeout_is_recorded_as_timeout(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.result == HealthStatus.FAILED
        assert outcome.status_code is None
        assert outcome.error_type == ErrorType.TIMEOUT

    @pytest.mark.anyio
    async def test_dns_failure_is_distinguished_from_other_connect_errors(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(
                "[Errno 11001] getaddrinfo failed", request=request
            )

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.error_type == ErrorType.DNS_FAILURE

    @pytest.mark.anyio
    async def test_refused_connection_is_a_connection_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused", request=request)

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.error_type == ErrorType.CONNECTION_ERROR

    @pytest.mark.anyio
    async def test_tls_failure_is_recorded_as_an_ssl_error(self):
        """A certificate problem is detected from the wrapped exception."""

        def handler(request: httpx.Request) -> httpx.Response:
            error = httpx.ConnectError("connect failed", request=request)
            error.__cause__ = ssl.SSLCertVerificationError("certificate expired")
            raise error

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.error_type == ErrorType.SSL_ERROR

    @pytest.mark.anyio
    async def test_unanticipated_exception_does_not_escape(self):
        """An unexpected error must be recorded, not raised.

        perform_check runs for every endpoint on every scheduler pass. An
        exception escaping it would stop checks for every other endpoint, so
        one broken endpoint must not be able to halt the engine.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            raise RuntimeError("something nobody planned for")

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert outcome.result == HealthStatus.FAILED
        assert outcome.error_type == ErrorType.INTERNAL_ERROR


class TestSecrecyOfErrorDetail:
    @pytest.mark.anyio
    async def test_error_detail_never_contains_query_parameters(self):
        """Tokens travel in query strings, so they must not reach the log."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused", request=request)

        endpoint = make_endpoint(
            url="https://api.example.com/v1/pay?api_key=SUPERSECRET"
        )

        async with client_returning(handler) as client:
            outcome = await perform_check(client, endpoint)

        assert "SUPERSECRET" not in outcome.error_detail
        assert "<redacted>" in outcome.error_detail

    @pytest.mark.anyio
    async def test_error_detail_never_contains_credentials_in_the_authority(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        endpoint = make_endpoint(url="https://admin:hunter2@api.example.com/v1")

        async with client_returning(handler) as client:
            outcome = await perform_check(client, endpoint)

        assert "hunter2" not in outcome.error_detail
        assert "admin" not in outcome.error_detail

    @pytest.mark.anyio
    async def test_error_detail_is_bounded(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("x" * 5000, request=request)

        async with client_returning(handler) as client:
            outcome = await perform_check(client, make_endpoint())

        assert len(outcome.error_detail) <= 500


class TestSanitizeUrl:
    def test_query_string_is_redacted(self):
        assert (
            sanitize_url("https://a.example/p?token=abc")
            == "https://a.example/p?<redacted>"
        )

    def test_userinfo_is_removed(self):
        assert sanitize_url("https://u:p@a.example/p") == "https://a.example/p"

    def test_port_is_preserved(self):
        assert sanitize_url("http://a.example:8080/p") == "http://a.example:8080/p"

    def test_plain_url_is_unchanged(self):
        assert sanitize_url("https://a.example/v1/status") == (
            "https://a.example/v1/status"
        )


class TestRecordCheck:
    def test_result_is_stored_and_endpoint_status_updated(self, db_session):
        endpoint = Endpoint(name="Example", url="https://api.example.com")
        db_session.add(endpoint)
        db_session.commit()

        outcome = CheckOutcome(
            status_code=500,
            response_time_ms=1200.5,
            result=HealthStatus.FAILED,
            error_type=ErrorType.HTTP_SERVER_ERROR,
            error_detail="HTTP 500 is not an expected status",
        )
        record = record_check(db_session, endpoint, outcome)

        assert record.id is not None
        assert record.endpoint_id == endpoint.id
        assert record.status_code == 500
        assert record.result == HealthStatus.FAILED
        assert record.error_type == ErrorType.HTTP_SERVER_ERROR
        assert endpoint.last_status == HealthStatus.FAILED

    def test_next_check_is_scheduled_one_interval_ahead(self, db_session):
        """The schedule advances from now, not from the previous due time.

        Advancing from the previous value would make a monitor that fell
        behind fire a burst of catch-up checks for every missed interval.
        """
        from datetime import datetime, timedelta, timezone

        endpoint = Endpoint(
            name="Example",
            url="https://api.example.com",
            interval_seconds=60,
            # An hour overdue, as if the monitor had been stopped.
            next_check_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db_session.add(endpoint)
        db_session.commit()

        before = datetime.now(timezone.utc)
        record_check(
            db_session,
            endpoint,
            CheckOutcome(200, 100.0, HealthStatus.OPERATIONAL),
        )

        assert endpoint.next_check_at >= before + timedelta(seconds=59)
        assert endpoint.next_check_at <= before + timedelta(seconds=61)

    def test_deleting_an_endpoint_removes_its_results(self, db_session):
        """History must not outlive the endpoint it describes."""
        from app.models import MonitoringResult

        endpoint = Endpoint(name="Example", url="https://api.example.com")
        db_session.add(endpoint)
        db_session.commit()

        record_check(
            db_session,
            endpoint,
            CheckOutcome(200, 100.0, HealthStatus.OPERATIONAL),
        )
        assert db_session.query(MonitoringResult).count() == 1

        db_session.delete(endpoint)
        db_session.commit()

        assert db_session.query(MonitoringResult).count() == 0
