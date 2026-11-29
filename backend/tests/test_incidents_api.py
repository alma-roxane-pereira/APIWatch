"""Tests for the incident HTTP routes."""

from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    Endpoint,
    ErrorType,
    HealthStatus,
    Incident,
    IncidentStatus,
    MonitoringResult,
    utcnow,
)

# Anchored to the real clock rather than to a fixed instant, because the
# manual-close route stamps the recovery time from the real clock. A frozen
# NOW set in the future made a hand-closed incident recover two hours before
# it started, which is how the missing ordering invariant was found.
NOW = utcnow()


@pytest.fixture
def seeded(db_session):
    """Two endpoints: one currently failing, one with a resolved incident.

    Built directly rather than by driving checks, so each test states only
    the shape it needs and a change to the detection rules does not rewrite
    every route test.
    """
    broken = Endpoint(name="Payment", url="https://api.example.com/pay")
    recovered = Endpoint(name="Search", url="https://api.example.com/search")
    db_session.add_all([broken, recovered])
    db_session.commit()

    ongoing = Incident(
        endpoint_id=broken.id,
        title="Payment is returning a server error",
        status=IncidentStatus.OPEN,
        error_type=ErrorType.HTTP_SERVER_ERROR,
        started_at=NOW - timedelta(minutes=30),
        last_failure_at=NOW - timedelta(minutes=1),
        failure_count=6,
    )
    closed = Incident(
        endpoint_id=recovered.id,
        title="Search is not responding within its timeout",
        status=IncidentStatus.RESOLVED,
        error_type=ErrorType.TIMEOUT,
        started_at=NOW - timedelta(hours=5),
        last_failure_at=NOW - timedelta(hours=4, minutes=30),
        resolved_at=NOW - timedelta(hours=4),
        failure_count=4,
    )
    db_session.add_all([ongoing, closed])
    db_session.commit()

    # One failure inside the ongoing incident's window, and one successful
    # check from well before it started, so the detail route's windowing can
    # be tested.
    db_session.add_all(
        [
            MonitoringResult(
                endpoint_id=broken.id,
                status_code=500,
                response_time_ms=120.0,
                result=HealthStatus.FAILED,
                error_type=ErrorType.HTTP_SERVER_ERROR,
                checked_at=NOW - timedelta(minutes=10),
            ),
            MonitoringResult(
                endpoint_id=broken.id,
                status_code=200,
                response_time_ms=90.0,
                result=HealthStatus.OPERATIONAL,
                checked_at=NOW - timedelta(hours=2),
            ),
        ]
    )
    db_session.commit()

    return {
        "broken": broken,
        "recovered": recovered,
        "ongoing": ongoing,
        "closed": closed,
    }


class TestListing:
    def test_lists_all_incidents_newest_first(self, client, seeded):
        response = client.get("/api/incidents")
        assert response.status_code == 200

        body = response.json()
        assert len(body) == 2
        assert body[0]["id"] == seeded["ongoing"].id

    def test_unresolved_only_spans_open_and_investigating(
        self, client, db_session, seeded
    ):
        """Still being broken covers two states, which is why the flag exists.

        A caller filtering on status alone would have to know that and make
        two requests.
        """
        seeded["ongoing"].status = IncidentStatus.INVESTIGATING
        db_session.commit()

        body = client.get("/api/incidents", params={"unresolved_only": True}).json()
        assert [item["id"] for item in body] == [seeded["ongoing"].id]

    def test_filters_by_endpoint(self, client, seeded):
        body = client.get(
            "/api/incidents", params={"endpoint_id": seeded["recovered"].id}
        ).json()
        assert [item["id"] for item in body] == [seeded["closed"].id]

    def test_filters_by_status(self, client, seeded):
        body = client.get("/api/incidents", params={"status": "resolved"}).json()
        assert [item["id"] for item in body] == [seeded["closed"].id]

    def test_rejects_an_unknown_status(self, client, seeded):
        response = client.get("/api/incidents", params={"status": "mostly_fine"})
        assert response.status_code == 422
        assert "investigating" in response.json()["detail"][0]["msg"]

    def test_an_ongoing_incident_reports_no_duration(self, client, seeded):
        body = client.get("/api/incidents", params={"unresolved_only": True}).json()
        assert body[0]["duration_seconds"] is None
        assert body[0]["is_resolved"] is False

    def test_a_resolved_incident_reports_its_duration(self, client, seeded):
        body = client.get("/api/incidents", params={"status": "resolved"}).json()
        # Started five hours ago, recovered four hours ago.
        assert body[0]["duration_seconds"] == 3600
        assert body[0]["is_resolved"] is True

    def test_pagination(self, client, seeded):
        first = client.get("/api/incidents", params={"limit": 1}).json()
        second = client.get("/api/incidents", params={"limit": 1, "offset": 1}).json()
        assert len(first) == len(second) == 1
        assert first[0]["id"] != second[0]["id"]

    def test_no_stored_credentials_are_exposed(self, client, seeded):
        """An incident must not become a new route to stored headers.

        EndpointRead omits headers deliberately. The incident payload is
        checked explicitly so that adding a field later cannot quietly
        reintroduce them through a different route.
        """
        text = client.get("/api/incidents").text.lower()
        assert "header" not in text
        assert "authorization" not in text


class TestDetail:
    def test_returns_the_incident_with_its_checks(self, client, seeded):
        response = client.get(f"/api/incidents/{seeded['ongoing'].id}")
        assert response.status_code == 200

        body = response.json()
        assert body["failure_count"] == 6
        assert len(body["results"]) == 1
        assert body["results"][0]["status_code"] == 500

    def test_checks_from_before_the_incident_are_excluded(self, client, seeded):
        """Bounded by the incident's own window, not by plain recency.

        The seeded endpoint has a successful check from two hours before the
        incident started. Including it would misrepresent the outage.
        """
        body = client.get(f"/api/incidents/{seeded['ongoing'].id}").json()
        assert all(item["result"] == HealthStatus.FAILED for item in body["results"])

    def test_a_resolved_incident_shows_only_its_own_window(
        self, client, db_session, seeded
    ):
        """A check recorded after recovery belongs to no incident."""
        db_session.add(
            MonitoringResult(
                endpoint_id=seeded["recovered"].id,
                status_code=200,
                response_time_ms=50.0,
                result=HealthStatus.OPERATIONAL,
                checked_at=NOW - timedelta(minutes=1),
            )
        )
        db_session.commit()

        body = client.get(f"/api/incidents/{seeded['closed'].id}").json()
        assert body["results"] == []

    def test_unknown_incident_is_404(self, client, seeded):
        assert client.get("/api/incidents/9999").status_code == 404


class TestPatch:
    def test_marking_as_investigating(self, client, seeded):
        response = client.patch(
            f"/api/incidents/{seeded['ongoing'].id}",
            json={"status": "investigating"},
        )
        assert response.status_code == 200

        body = response.json()
        assert body["status"] == "investigating"
        assert body["resolved_at"] is None
        assert body["is_resolved"] is False

    def test_closing_by_hand_sets_a_recovery_time(self, client, seeded):
        body = client.patch(
            f"/api/incidents/{seeded['ongoing'].id}", json={"status": "resolved"}
        ).json()
        assert body["resolved_at"] is not None
        assert body["duration_seconds"] > 0

    def test_reopening_clears_the_recovery_time(self, client, seeded):
        """status and resolved_at must never disagree.

        A reopened incident keeping its old recovery time would appear in
        duration figures as an outage that had already ended.
        """
        body = client.patch(
            f"/api/incidents/{seeded['closed'].id}", json={"status": "open"}
        ).json()
        assert body["resolved_at"] is None
        assert body["duration_seconds"] is None

    def test_an_unknown_status_is_rejected(self, client, seeded):
        response = client.patch(
            f"/api/incidents/{seeded['ongoing'].id}", json={"status": "mostly_fine"}
        )
        assert response.status_code == 422

    def test_an_empty_patch_changes_nothing(self, client, seeded):
        body = client.patch(f"/api/incidents/{seeded['ongoing'].id}", json={}).json()
        assert body["status"] == IncidentStatus.OPEN

    def test_the_monitors_observations_cannot_be_rewritten(self, client, seeded):
        """failure_count and started_at are evidence, not client input.

        Pydantic ignores unknown fields rather than rejecting them, so these
        are silently dropped; the assertion is that they had no effect.
        """
        body = client.patch(
            f"/api/incidents/{seeded['ongoing'].id}",
            json={"failure_count": 999, "started_at": "2020-01-01T00:00:00Z"},
        ).json()
        assert body["failure_count"] == 6
        assert body["started_at"] == seeded["ongoing"].started_at.isoformat().replace(
            "+00:00", "Z"
        )

    def test_unknown_incident_is_404(self, client, seeded):
        response = client.patch("/api/incidents/9999", json={"status": "open"})
        assert response.status_code == 404
