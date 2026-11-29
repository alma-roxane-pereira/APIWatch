"""Tests for the analytics and log routes."""

import httpx
import pytest

from app.main import app
from app.models import ErrorType, HealthStatus
from app.monitoring import get_http_client


@pytest.fixture
def mock_http():
    def install(handler):
        async def override():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                yield client

        app.dependency_overrides[get_http_client] = override

    yield install
    app.dependency_overrides.pop(get_http_client, None)


def register(client, valid_payload, **overrides):
    response = client.post("/api/endpoints", json={**valid_payload, **overrides})
    assert response.status_code == 201
    return response.json()


class TestOverview:
    def test_empty_platform_returns_a_usable_shape(self, client):
        """A dashboard with no data must still render.

        Every count is present and zero rather than absent, so the UI never
        has to decide what a missing key means.
        """
        body = client.get("/api/analytics/overview").json()

        assert body["total_endpoints"] == 0
        assert body["total_checks"] == 0
        assert body["uptime_percent"] is None
        assert body["average_response_ms"] is None
        assert body["status_counts"]["failed"] == 0
        assert body["slowest_endpoints"] == []

    def test_registered_endpoint_appears_in_the_counts(self, client, valid_payload):
        register(client, valid_payload)
        body = client.get("/api/analytics/overview").json()

        assert body["total_endpoints"] == 1
        assert body["active_endpoints"] == 1
        assert body["status_counts"]["unknown"] == 1

    def test_checks_are_reflected_in_the_figures(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(200))
        endpoint = register(client, valid_payload, expected_status_codes=[200])
        client.post(f"/api/endpoints/{endpoint['id']}/check")

        body = client.get("/api/analytics/overview").json()
        assert body["total_checks"] == 1
        assert body["up_checks"] == 1
        assert body["uptime_percent"] == 100.0
        assert body["average_response_ms"] is not None
        assert body["status_counts"]["operational"] == 1

    def test_a_failure_lowers_uptime_and_is_categorised(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(500))
        endpoint = register(client, valid_payload, expected_status_codes=[200])
        client.post(f"/api/endpoints/{endpoint['id']}/check")

        body = client.get("/api/analytics/overview").json()
        assert body["uptime_percent"] == 0.0
        assert body["down_checks"] == 1
        assert body["error_counts"][ErrorType.HTTP_SERVER_ERROR] == 1

    def test_window_is_bounded(self, client):
        assert client.get("/api/analytics/overview?hours=0").status_code == 422
        assert client.get("/api/analytics/overview?hours=100000").status_code == 422

    def test_slowest_endpoints_are_ranked(self, client, valid_payload, mock_http):
        mock_http(lambda request: httpx.Response(200))
        first = register(client, valid_payload, name="First")
        second = register(client, valid_payload, name="Second")

        client.post(f"/api/endpoints/{first['id']}/check")
        client.post(f"/api/endpoints/{second['id']}/check")

        body = client.get("/api/analytics/overview").json()
        assert len(body["slowest_endpoints"]) == 2
        averages = [item["average_response_ms"] for item in body["slowest_endpoints"]]
        assert averages == sorted(averages, reverse=True)


class TestEndpointAnalytics:
    def test_unknown_endpoint_returns_404(self, client):
        assert client.get("/api/endpoints/9999/analytics").status_code == 404

    def test_unchecked_endpoint_reports_no_uptime(self, client, valid_payload):
        endpoint = register(client, valid_payload)
        body = client.get(f"/api/endpoints/{endpoint['id']}/analytics").json()

        assert body["total_checks"] == 0
        assert body["uptime_percent"] is None
        assert body["consecutive_failures"] == 0

    def test_trend_has_one_point_per_bucket(self, client, valid_payload):
        endpoint = register(client, valid_payload)
        body = client.get(
            f"/api/endpoints/{endpoint['id']}/analytics?hours=12&buckets=12"
        ).json()

        assert len(body["trend"]) == 12
        assert all(point["average_ms"] is None for point in body["trend"])

    def test_bucket_count_is_bounded(self, client, valid_payload):
        endpoint = register(client, valid_payload)
        assert (
            client.get(f"/api/endpoints/{endpoint['id']}/analytics?buckets=0").status_code
            == 422
        )
        assert (
            client.get(
                f"/api/endpoints/{endpoint['id']}/analytics?buckets=5000"
            ).status_code
            == 422
        )

    def test_consecutive_failures_are_reported(
        self, client, valid_payload, mock_http
    ):
        """The signal incident detection will use on day five."""
        mock_http(lambda request: httpx.Response(503))
        endpoint = register(client, valid_payload, expected_status_codes=[200])

        for _ in range(3):
            client.post(f"/api/endpoints/{endpoint['id']}/check")

        body = client.get(f"/api/endpoints/{endpoint['id']}/analytics").json()
        assert body["consecutive_failures"] == 3
        assert body["uptime_percent"] == 0.0
        assert body["error_counts"][ErrorType.HTTP_SERVER_ERROR] == 3

    def test_degradation_reports_why_it_cannot_judge(self, client, valid_payload):
        """A verdict with no data must say so rather than claim health."""
        endpoint = register(client, valid_payload)
        body = client.get(f"/api/endpoints/{endpoint['id']}/analytics").json()

        assert body["degradation"]["is_degrading"] is False
        assert "Not enough samples" in body["degradation"]["reason"]

    def test_analytics_are_scoped_to_one_endpoint(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(200))
        first = register(client, valid_payload, name="First")
        second = register(client, valid_payload, name="Second")

        client.post(f"/api/endpoints/{first['id']}/check")

        assert (
            client.get(f"/api/endpoints/{first['id']}/analytics").json()["total_checks"]
            == 1
        )
        assert (
            client.get(f"/api/endpoints/{second['id']}/analytics").json()[
                "total_checks"
            ]
            == 0
        )


class TestLogs:
    def test_empty_log(self, client):
        assert client.get("/api/logs").json() == []

    def test_log_spans_every_endpoint(self, client, valid_payload, mock_http):
        mock_http(lambda request: httpx.Response(200))
        first = register(client, valid_payload, name="First")
        second = register(client, valid_payload, name="Second")

        client.post(f"/api/endpoints/{first['id']}/check")
        client.post(f"/api/endpoints/{second['id']}/check")

        assert len(client.get("/api/logs").json()) == 2

    def test_log_can_be_filtered_by_endpoint(self, client, valid_payload, mock_http):
        mock_http(lambda request: httpx.Response(200))
        first = register(client, valid_payload, name="First")
        second = register(client, valid_payload, name="Second")

        client.post(f"/api/endpoints/{first['id']}/check")
        client.post(f"/api/endpoints/{second['id']}/check")

        rows = client.get(f"/api/logs?endpoint_id={first['id']}").json()
        assert len(rows) == 1
        assert rows[0]["endpoint_id"] == first["id"]

    def test_log_can_be_filtered_by_result(self, client, valid_payload, mock_http):
        remaining = [200, 500]

        def handler(request):
            return httpx.Response(remaining.pop(0))

        mock_http(handler)
        endpoint = register(client, valid_payload, expected_status_codes=[200])
        client.post(f"/api/endpoints/{endpoint['id']}/check")
        client.post(f"/api/endpoints/{endpoint['id']}/check")

        failed = client.get(f"/api/logs?result={HealthStatus.FAILED}").json()
        assert len(failed) == 1
        assert failed[0]["status_code"] == 500

    def test_log_can_be_filtered_by_error_type(self, client, valid_payload, mock_http):
        def handler(request):
            raise httpx.ReadTimeout("timed out", request=request)

        mock_http(handler)
        endpoint = register(client, valid_payload)
        client.post(f"/api/endpoints/{endpoint['id']}/check")

        rows = client.get(f"/api/logs?error_type={ErrorType.TIMEOUT}").json()
        assert len(rows) == 1
        assert client.get("/api/logs?error_type=dns_failure").json() == []

    def test_log_can_be_filtered_by_status_code(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(503))
        endpoint = register(client, valid_payload, expected_status_codes=[200])
        client.post(f"/api/endpoints/{endpoint['id']}/check")

        assert len(client.get("/api/logs?status_code=503").json()) == 1
        assert client.get("/api/logs?status_code=200").json() == []

    def test_filters_compose(self, client, valid_payload, mock_http):
        """Narrowing to one endpoint's failures must not return another's."""
        remaining = [500, 200]

        def handler(request):
            return httpx.Response(remaining.pop(0))

        mock_http(handler)
        first = register(client, valid_payload, name="First")
        second = register(client, valid_payload, name="Second")

        client.post(f"/api/endpoints/{first['id']}/check")
        client.post(f"/api/endpoints/{second['id']}/check")

        rows = client.get(
            f"/api/logs?endpoint_id={first['id']}&result={HealthStatus.FAILED}"
        ).json()
        assert len(rows) == 1
        assert rows[0]["endpoint_id"] == first["id"]

    def test_log_is_paginated_and_capped(self, client, valid_payload, mock_http):
        mock_http(lambda request: httpx.Response(200))
        endpoint = register(client, valid_payload)
        for _ in range(5):
            client.post(f"/api/endpoints/{endpoint['id']}/check")

        assert len(client.get("/api/logs?limit=2").json()) == 2
        assert len(client.get("/api/logs?limit=2&offset=4").json()) == 1
        assert client.get("/api/logs?limit=99999").status_code == 422

    def test_log_never_contains_stored_credentials(
        self, client, valid_payload, mock_http
    ):
        """The log is the most likely place for a secret to surface.

        Request headers are never recorded, and error messages have their URLs
        stripped of credentials and query parameters before storage.
        """

        def handler(request):
            raise httpx.ConnectError("Connection refused", request=request)

        mock_http(handler)
        endpoint = register(
            client,
            valid_payload,
            url="https://api.example.com/pay?api_key=SUPERSECRET",
            headers={"Authorization": "Bearer TOKENSECRET"},
        )
        client.post(f"/api/endpoints/{endpoint['id']}/check")

        response = client.get("/api/logs")
        assert "SUPERSECRET" not in response.text
        assert "TOKENSECRET" not in response.text
