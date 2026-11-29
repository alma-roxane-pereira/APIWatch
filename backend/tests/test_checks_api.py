"""Tests for the manual check and history endpoints."""

import httpx
import pytest

from app.main import app
from app.models import ErrorType, HealthStatus
from app.monitoring import get_http_client


@pytest.fixture
def mock_http(request):
    """Override the injected HTTP client with a mock transport.

    The client is a dependency rather than something the route constructs, so
    the manual-check endpoint can be tested end to end without any network
    access and with a chosen response.
    """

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


class TestManualCheck:
    def test_successful_check_is_recorded(self, client, valid_payload, mock_http):
        mock_http(lambda request: httpx.Response(200))
        endpoint = register(client, valid_payload, expected_status_codes=[200])

        response = client.post(f"/api/endpoints/{endpoint['id']}/check")
        assert response.status_code == 201

        body = response.json()
        assert body["status_code"] == 200
        assert body["result"] == HealthStatus.OPERATIONAL
        assert body["error_type"] is None
        assert body["endpoint_id"] == endpoint["id"]
        assert body["response_time_ms"] >= 0

    def test_failed_check_is_recorded_with_its_error_type(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(503))
        endpoint = register(client, valid_payload, expected_status_codes=[200])

        body = client.post(f"/api/endpoints/{endpoint['id']}/check").json()
        assert body["result"] == HealthStatus.FAILED
        assert body["error_type"] == ErrorType.HTTP_SERVER_ERROR

    def test_check_updates_the_endpoints_status(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(500))
        endpoint = register(client, valid_payload, expected_status_codes=[200])
        assert endpoint["last_status"] == HealthStatus.UNKNOWN

        client.post(f"/api/endpoints/{endpoint['id']}/check")

        refreshed = client.get(f"/api/endpoints/{endpoint['id']}").json()
        assert refreshed["last_status"] == HealthStatus.FAILED

    def test_check_advances_the_next_scheduled_check(
        self, client, valid_payload, mock_http
    ):
        """A manual check must not let a user exceed the configured interval.

        Because the manual path advances the schedule exactly as the scheduler
        does, pressing it repeatedly cannot cause the monitored service to be
        called more often than its interval permits.
        """
        mock_http(lambda request: httpx.Response(200))
        endpoint = register(client, valid_payload)
        before = endpoint["next_check_at"]

        client.post(f"/api/endpoints/{endpoint['id']}/check")

        after = client.get(f"/api/endpoints/{endpoint['id']}").json()["next_check_at"]
        assert after > before

    def test_timeout_is_recorded_rather_than_raised(
        self, client, valid_payload, mock_http
    ):
        """An unreachable endpoint is data, not an API error.

        The request to APIWatch succeeded; what failed is the monitored
        service. Returning 5xx here would conflate the two.
        """

        def handler(request):
            raise httpx.ReadTimeout("timed out", request=request)

        mock_http(handler)
        endpoint = register(client, valid_payload)

        response = client.post(f"/api/endpoints/{endpoint['id']}/check")
        assert response.status_code == 201

        body = response.json()
        assert body["status_code"] is None
        assert body["result"] == HealthStatus.FAILED
        assert body["error_type"] == ErrorType.TIMEOUT

    def test_checking_an_unknown_endpoint_returns_404(self, client, mock_http):
        mock_http(lambda request: httpx.Response(200))
        assert client.post("/api/endpoints/9999/check").status_code == 404


class TestHistory:
    def test_history_is_empty_before_any_check(self, client, valid_payload):
        endpoint = register(client, valid_payload)
        response = client.get(f"/api/endpoints/{endpoint['id']}/history")
        assert response.status_code == 200
        assert response.json() == []

    def test_history_returns_recorded_checks_newest_first(
        self, client, valid_payload, mock_http
    ):
        statuses = [200, 500, 200]
        remaining = list(statuses)

        def handler(request):
            return httpx.Response(remaining.pop(0))

        mock_http(handler)
        endpoint = register(client, valid_payload, expected_status_codes=[200])

        for _ in statuses:
            client.post(f"/api/endpoints/{endpoint['id']}/check")

        history = client.get(f"/api/endpoints/{endpoint['id']}/history").json()
        assert len(history) == 3
        # Ties on checked_at are broken by descending id, so the most recently
        # inserted row comes first even when timestamps match.
        assert [item["id"] for item in history] == sorted(
            (item["id"] for item in history), reverse=True
        )

    def test_history_can_be_filtered_by_result(
        self, client, valid_payload, mock_http
    ):
        remaining = [200, 500, 200]

        def handler(request):
            return httpx.Response(remaining.pop(0))

        mock_http(handler)
        endpoint = register(client, valid_payload, expected_status_codes=[200])
        for _ in range(3):
            client.post(f"/api/endpoints/{endpoint['id']}/check")

        failed = client.get(
            f"/api/endpoints/{endpoint['id']}/history",
            params={"result": HealthStatus.FAILED},
        ).json()

        assert len(failed) == 1
        assert failed[0]["status_code"] == 500

    def test_history_is_paginated(self, client, valid_payload, mock_http):
        mock_http(lambda request: httpx.Response(200))
        endpoint = register(client, valid_payload)
        for _ in range(5):
            client.post(f"/api/endpoints/{endpoint['id']}/check")

        page = client.get(
            f"/api/endpoints/{endpoint['id']}/history",
            params={"limit": 2, "offset": 0},
        ).json()
        assert len(page) == 2

        second = client.get(
            f"/api/endpoints/{endpoint['id']}/history",
            params={"limit": 2, "offset": 2},
        ).json()
        assert len(second) == 2
        assert {item["id"] for item in page}.isdisjoint(
            item["id"] for item in second
        )

    def test_history_limit_is_capped(self, client, valid_payload):
        """An unbounded history query is the first thing to become slow."""
        endpoint = register(client, valid_payload)
        response = client.get(
            f"/api/endpoints/{endpoint['id']}/history", params={"limit": 99999}
        )
        assert response.status_code == 422

    def test_history_for_unknown_endpoint_returns_404(self, client):
        assert client.get("/api/endpoints/9999/history").status_code == 404

    def test_history_of_one_endpoint_excludes_another(
        self, client, valid_payload, mock_http
    ):
        """History must be scoped to the endpoint it was requested for."""
        mock_http(lambda request: httpx.Response(200))
        first = register(client, valid_payload, name="First")
        second = register(client, valid_payload, name="Second")

        client.post(f"/api/endpoints/{first['id']}/check")

        assert len(client.get(f"/api/endpoints/{first['id']}/history").json()) == 1
        assert client.get(f"/api/endpoints/{second['id']}/history").json() == []
