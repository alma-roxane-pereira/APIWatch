"""Tests that the URL policy is enforced on every path that sets a URL.

A guard that exists but is not wired into every entry point is not a guard.
These tests exercise the HTTP surface rather than the policy module, so they
would fail if the policy were correct but uncalled.
"""

import httpx
import pytest

from app.main import app
from app.models import ErrorType, HealthStatus
from app.monitoring import get_http_client

BLOCKED_URLS = [
    "http://127.0.0.1:8000/api/health",
    "http://localhost:8000/api/health",
    "http://10.0.0.1/admin",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "file:///etc/passwd",
    "gopher://127.0.0.1:6379/_FLUSHALL",
    "https://admin:hunter2@api.example.com/v1",
]


class TestRegistration:
    @pytest.mark.parametrize("url", BLOCKED_URLS)
    def test_blocked_url_cannot_be_registered(self, client, valid_payload, url):
        response = client.post("/api/endpoints", json={**valid_payload, "url": url})
        assert response.status_code == 422

    def test_rejection_explains_why(self, client, valid_payload):
        """The message must tell a developer what to change.

        A bare 422 on a URL that looks valid is confusing, so the reason code
        and a readable message are both returned.
        """
        response = client.post(
            "/api/endpoints",
            json={**valid_payload, "url": "http://169.254.169.254/latest/"},
        )
        detail = response.json()["detail"][0]

        assert detail["loc"] == ["body", "url"]
        assert detail["type"] == "url_policy.blocked_address"
        assert "not a public internet address" in detail["msg"]

    def test_hostname_resolving_to_a_private_address_cannot_be_registered(
        self, client, valid_payload, resolver
    ):
        """Validation must happen after resolution, not on the text."""
        resolver.map("evil.example.com", "127.0.0.1")
        response = client.post(
            "/api/endpoints",
            json={**valid_payload, "url": "https://evil.example.com/v1"},
        )
        assert response.status_code == 422

    def test_blocked_registration_stores_nothing(self, client, valid_payload):
        client.post(
            "/api/endpoints", json={**valid_payload, "url": "http://127.0.0.1/"}
        )
        assert client.get("/api/endpoints").json() == []

    def test_public_url_is_still_accepted(self, client, valid_payload):
        response = client.post("/api/endpoints", json=valid_payload)
        assert response.status_code == 201


class TestUpdate:
    """The path most easily left unguarded."""

    @pytest.mark.parametrize("url", BLOCKED_URLS)
    def test_endpoint_cannot_be_repointed_at_a_blocked_url(
        self, client, valid_payload, url
    ):
        """Register something public, then try to move it somewhere internal.

        A guard applied only on creation would let this through, which is why
        both paths call the same validator.
        """
        created = client.post("/api/endpoints", json=valid_payload).json()

        response = client.patch(
            f"/api/endpoints/{created['id']}", json={"url": url}
        )
        assert response.status_code == 422

    def test_a_refused_update_leaves_the_url_unchanged(self, client, valid_payload):
        created = client.post("/api/endpoints", json=valid_payload).json()

        client.patch(
            f"/api/endpoints/{created['id']}",
            json={"url": "http://169.254.169.254/"},
        )

        current = client.get(f"/api/endpoints/{created['id']}").json()
        assert current["url"] == valid_payload["url"]

    def test_an_update_that_does_not_touch_the_url_is_unaffected(
        self, client, valid_payload
    ):
        """Validation runs only when the URL is part of the update."""
        created = client.post("/api/endpoints", json=valid_payload).json()

        response = client.patch(
            f"/api/endpoints/{created['id']}", json={"name": "Renamed"}
        )
        assert response.status_code == 200
        assert response.json()["name"] == "Renamed"

    def test_url_can_be_changed_to_another_public_url(self, client, valid_payload):
        created = client.post("/api/endpoints", json=valid_payload).json()

        response = client.patch(
            f"/api/endpoints/{created['id']}",
            json={"url": "https://other.example.com/health"},
        )
        assert response.status_code == 200
        assert response.json()["url"] == "https://other.example.com/health"


class TestCheckTimeRevalidation:
    """DNS can change after registration, so the check revalidates."""

    @pytest.fixture
    def mock_http(self):
        def install(handler):
            async def override():
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as client:
                    yield client

            app.dependency_overrides[get_http_client] = override

        yield install
        app.dependency_overrides.pop(get_http_client, None)

    def test_a_repointed_dns_record_is_refused_at_check_time(
        self, client, valid_payload, resolver, mock_http
    ):
        """Registration passed; the record then changed to an internal address.

        The request must not be sent, and the refusal must be recorded as a
        blocked destination rather than reported as a healthy check.
        """
        requests_sent = []

        def handler(request):
            requests_sent.append(request)
            return httpx.Response(200)

        mock_http(handler)

        created = client.post("/api/endpoints", json=valid_payload).json()

        # The attacker changes DNS after registration succeeded.
        resolver.map("example.com", "169.254.169.254")

        body = client.post(f"/api/endpoints/{created['id']}/check").json()

        assert requests_sent == []
        assert body["result"] == HealthStatus.FAILED
        assert body["error_type"] == ErrorType.BLOCKED_DESTINATION
        assert body["status_code"] is None

    def test_an_unchanged_record_still_checks_normally(
        self, client, valid_payload, mock_http
    ):
        mock_http(lambda request: httpx.Response(200))
        created = client.post("/api/endpoints", json=valid_payload).json()

        body = client.post(f"/api/endpoints/{created['id']}/check").json()
        assert body["result"] == HealthStatus.OPERATIONAL

    def test_the_blocked_detail_does_not_leak_query_parameters(
        self, client, valid_payload, resolver, mock_http
    ):
        mock_http(lambda request: httpx.Response(200))
        created = client.post(
            "/api/endpoints",
            json={**valid_payload, "url": "https://example.com/v1?api_key=SECRET"},
        ).json()

        resolver.map("example.com", "127.0.0.1")
        body = client.post(f"/api/endpoints/{created['id']}/check").json()

        assert body["error_type"] == ErrorType.BLOCKED_DESTINATION
        assert "SECRET" not in body["error_detail"]
