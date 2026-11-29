"""Integration tests for the endpoint management API."""


def test_health_check_reports_ok(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_register_endpoint_returns_created(client, valid_payload):
    response = client.post("/api/endpoints", json=valid_payload)
    assert response.status_code == 201

    body = response.json()
    assert body["name"] == "Payment Service"
    assert body["expected_status_codes"] == [200, 201]
    assert body["last_status"] == "unknown"
    assert body["next_check_at"] is not None


def test_stored_headers_are_never_returned(client, valid_payload):
    """Credentials must be write-only across the HTTP boundary.

    This is the test that matters most in this file. Request headers may hold
    bearer tokens and API keys; a response schema that includes them would
    publish every stored credential to any client that can list endpoints.
    """
    payload = {**valid_payload, "headers": {"Authorization": "Bearer SECRET123"}}

    created = client.post("/api/endpoints", json=payload)
    assert created.status_code == 201
    assert "SECRET123" not in created.text
    assert "headers" not in created.json()
    assert created.json()["has_headers"] is True

    listed = client.get("/api/endpoints")
    assert "SECRET123" not in listed.text

    fetched = client.get(f"/api/endpoints/{created.json()['id']}")
    assert "SECRET123" not in fetched.text


def test_has_headers_is_false_when_none_configured(client, valid_payload):
    response = client.post("/api/endpoints", json=valid_payload)
    assert response.json()["has_headers"] is False


def test_list_returns_registered_endpoints(client, valid_payload):
    assert client.get("/api/endpoints").json() == []

    client.post("/api/endpoints", json=valid_payload)
    client.post("/api/endpoints", json={**valid_payload, "name": "Second"})

    listed = client.get("/api/endpoints").json()
    assert len(listed) == 2
    assert {item["name"] for item in listed} == {"Payment Service", "Second"}


def test_get_unknown_endpoint_returns_404(client):
    assert client.get("/api/endpoints/9999").status_code == 404


def test_partial_update_leaves_other_fields_unchanged(client, valid_payload):
    """A PATCH must not reset fields the client did not mention.

    Without exclude_unset on the update, omitted fields are filled with schema
    defaults and silently overwrite stored configuration.
    """
    created = client.post("/api/endpoints", json=valid_payload).json()

    updated = client.patch(
        f"/api/endpoints/{created['id']}", json={"name": "Renamed"}
    )
    assert updated.status_code == 200

    body = updated.json()
    assert body["name"] == "Renamed"
    assert body["interval_seconds"] == 300
    assert body["expected_status_codes"] == [200, 201]
    assert body["method"] == "POST"


def test_delete_removes_the_endpoint(client, valid_payload):
    created = client.post("/api/endpoints", json=valid_payload).json()

    assert client.delete(f"/api/endpoints/{created['id']}").status_code == 204
    assert client.get(f"/api/endpoints/{created['id']}").status_code == 404
    assert client.get("/api/endpoints").json() == []


def test_delete_unknown_endpoint_returns_404(client):
    assert client.delete("/api/endpoints/9999").status_code == 404


class TestValidation:
    """Invalid registration payloads must be rejected with 422."""

    def test_empty_name_is_rejected(self, client, valid_payload):
        response = client.post(
            "/api/endpoints", json={**valid_payload, "name": ""}
        )
        assert response.status_code == 422

    def test_unknown_http_method_is_rejected(self, client, valid_payload):
        response = client.post(
            "/api/endpoints", json={**valid_payload, "method": "FETCH"}
        )
        assert response.status_code == 422

    def test_interval_below_minimum_is_rejected(self, client, valid_payload):
        response = client.post(
            "/api/endpoints", json={**valid_payload, "interval_seconds": 5}
        )
        assert response.status_code == 422

    def test_timeout_above_maximum_is_rejected(self, client, valid_payload):
        response = client.post(
            "/api/endpoints", json={**valid_payload, "timeout_seconds": 999}
        )
        assert response.status_code == 422

    def test_empty_expected_status_codes_is_rejected(self, client, valid_payload):
        """An endpoint with no acceptable status code could never be healthy."""
        response = client.post(
            "/api/endpoints", json={**valid_payload, "expected_status_codes": []}
        )
        assert response.status_code == 422

    def test_nonsense_status_code_is_rejected(self, client, valid_payload):
        response = client.post(
            "/api/endpoints",
            json={**valid_payload, "expected_status_codes": [999]},
        )
        assert response.status_code == 422

    def test_missing_required_fields_are_rejected(self, client):
        assert client.post("/api/endpoints", json={}).status_code == 422
