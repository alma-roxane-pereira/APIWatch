"""Tests for the diagnosis HTTP routes.

The provider is stubbed at the service boundary, so these exercise the route's
own behaviour: caching, staleness, honest failure reporting, and the fact that
a GET never spends money.
"""

from datetime import timedelta

import pytest

from app.diagnosis import DiagnosisOutput, DiagnosisUnavailable
from app.models import (
    Endpoint,
    ErrorType,
    HealthStatus,
    Incident,
    IncidentStatus,
    MonitoringResult,
)
from app.routers import incidents as incidents_router

from .conftest import REFERENCE_NOW as NOW


@pytest.fixture
def incident(db_session):
    endpoint = Endpoint(name="Payment", url="https://api.example.com/pay")
    db_session.add(endpoint)
    db_session.commit()

    record = Incident(
        endpoint_id=endpoint.id,
        title="Payment is returning a server error",
        status=IncidentStatus.OPEN,
        error_type=ErrorType.HTTP_SERVER_ERROR,
        started_at=NOW - timedelta(minutes=10),
        last_failure_at=NOW - timedelta(minutes=1),
        failure_count=3,
    )
    db_session.add(record)
    db_session.commit()

    for offset in (10, 5, 1):
        db_session.add(
            MonitoringResult(
                endpoint_id=endpoint.id,
                status_code=503,
                response_time_ms=95.0,
                result=HealthStatus.FAILED,
                error_type=ErrorType.HTTP_SERVER_ERROR,
                error_detail="HTTP 503 is not an expected status",
                checked_at=NOW - timedelta(minutes=offset),
            )
        )
    db_session.commit()
    return record


def output(cause="A dependency behind the service is unavailable.") -> DiagnosisOutput:
    return DiagnosisOutput(
        probable_cause=cause,
        category="upstream_dependency",
        confidence="medium",
        reasoning="Three consecutive 503 responses at normal latency.",
        recommended_actions=["Check the dependency", "Review upstream error rates"],
        needs_more_data=False,
    )


@pytest.fixture
def stub_provider(monkeypatch):
    """Replace the provider call and count how many times it runs.

    The call count is the assertion that matters for caching: this feature
    bills per use, so "did it call again" is a correctness property and not an
    optimisation detail.
    """
    calls: list[dict] = []

    def make(result):
        def fake_diagnose(evidence, *, client=None):
            calls.append(evidence)
            return result

        monkeypatch.setattr(incidents_router.diagnosis_service, "diagnose", fake_diagnose)
        return calls

    make.calls = calls  # type: ignore[attr-defined]
    return make


class TestDiagnose:
    def test_produces_and_stores_a_diagnosis(self, client, incident, stub_provider):
        calls = stub_provider((output(), "model-x"))

        response = client.post(f"/api/incidents/{incident.id}/diagnose")
        assert response.status_code == 200

        body = response.json()
        assert body["category"] == "upstream_dependency"
        assert body["confidence"] == "medium"
        assert body["model"] == "model-x"
        assert body["recommended_actions"] == [
            "Check the dependency",
            "Review upstream error rates",
        ]
        assert body["is_stale"] is False
        assert len(calls) == 1

    def test_records_how_many_checks_were_analysed(self, client, incident, stub_provider):
        stub_provider((output(), "model-x"))
        body = client.post(f"/api/incidents/{incident.id}/diagnose").json()
        assert body["checks_sampled"] == 3

    def test_a_second_request_reuses_the_stored_answer(
        self, client, incident, stub_provider
    ):
        """The provider must not be called twice for an unchanged incident.

        Each call costs money and is non-deterministic, so re-running it would
        buy a differently worded version of the same answer.
        """
        calls = stub_provider((output(), "model-x"))

        first = client.post(f"/api/incidents/{incident.id}/diagnose").json()
        second = client.post(f"/api/incidents/{incident.id}/diagnose").json()

        assert len(calls) == 1
        assert first["id"] == second["id"]

    def test_force_re_runs_the_analysis(self, client, incident, stub_provider):
        calls = stub_provider((output(), "model-x"))

        first = client.post(f"/api/incidents/{incident.id}/diagnose").json()
        second = client.post(
            f"/api/incidents/{incident.id}/diagnose", params={"force": True}
        ).json()

        assert len(calls) == 2
        assert second["id"] != first["id"]

    def test_more_failures_invalidate_the_stored_answer(
        self, client, db_session, incident, stub_provider
    ):
        """New evidence the model never saw makes the answer stale."""
        calls = stub_provider((output(), "model-x"))

        client.post(f"/api/incidents/{incident.id}/diagnose")

        incident.failure_count = 9
        db_session.commit()

        client.post(f"/api/incidents/{incident.id}/diagnose")
        assert len(calls) == 2

    def test_unknown_incident_is_404(self, client, incident, stub_provider):
        calls = stub_provider((output(), "model-x"))
        assert client.post("/api/incidents/9999/diagnose").status_code == 404
        # The provider must not be consulted about an incident that does not
        # exist: that would be a way to spend money by guessing ids.
        assert len(calls) == 0


class TestUnavailability:
    """A provider failure is reported honestly, never dressed up as success.

    A monitoring tool that answered "no problem found" when it could not reach
    its analysis provider would be actively misleading.
    """

    def test_missing_credentials_returns_503_with_a_reason(
        self, client, incident, stub_provider
    ):
        stub_provider(
            DiagnosisUnavailable(
                reason="no_credentials",
                detail="No provider credential is configured.",
            )
        )

        response = client.post(f"/api/incidents/{incident.id}/diagnose")
        assert response.status_code == 503

        detail = response.json()["detail"]
        assert detail["reason"] == "no_credentials"
        assert detail["is_retryable"] is False
        assert "credential" in detail["detail"].lower()

    def test_a_rate_limit_is_marked_retryable(self, client, incident, stub_provider):
        """The frontend offers a retry on this and a config fix on the other."""
        stub_provider(
            DiagnosisUnavailable(reason="rate_limited", detail="Try again shortly.")
        )

        detail = client.post(f"/api/incidents/{incident.id}/diagnose").json()["detail"]
        assert detail["reason"] == "rate_limited"
        assert detail["is_retryable"] is True

    def test_nothing_is_stored_when_the_provider_fails(
        self, client, incident, stub_provider
    ):
        """A failed attempt must not leave a partial record behind."""
        stub_provider(DiagnosisUnavailable(reason="timeout", detail="Too slow."))

        client.post(f"/api/incidents/{incident.id}/diagnose")
        assert client.get(f"/api/incidents/{incident.id}/diagnosis").status_code == 404


class TestGetDiagnosis:
    def test_returns_404_before_any_diagnosis_exists(self, client, incident):
        assert client.get(f"/api/incidents/{incident.id}/diagnosis").status_code == 404

    def test_a_get_never_calls_the_provider(self, client, incident, stub_provider):
        """Loading a page must not spend money.

        A GET that triggered a paid call would be a trap for any client that
        prefetches, retries, or is opened twice.
        """
        calls = stub_provider((output(), "model-x"))

        client.get(f"/api/incidents/{incident.id}/diagnosis")
        assert len(calls) == 0

    def test_returns_the_stored_diagnosis(self, client, incident, stub_provider):
        stub_provider((output(), "model-x"))
        client.post(f"/api/incidents/{incident.id}/diagnose")

        body = client.get(f"/api/incidents/{incident.id}/diagnosis").json()
        assert body["category"] == "upstream_dependency"

    def test_returns_the_most_recent_of_several(self, client, incident, stub_provider):
        stub_provider((output("First answer."), "model-x"))
        client.post(f"/api/incidents/{incident.id}/diagnose")

        stub_provider((output("Second answer."), "model-y"))
        client.post(f"/api/incidents/{incident.id}/diagnose", params={"force": True})

        body = client.get(f"/api/incidents/{incident.id}/diagnosis").json()
        assert body["probable_cause"] == "Second answer."

    def test_marks_a_diagnosis_stale_once_the_incident_moves_on(
        self, client, db_session, incident, stub_provider
    ):
        """The UI needs to say that an answer describes an earlier state."""
        stub_provider((output(), "model-x"))
        client.post(f"/api/incidents/{incident.id}/diagnose")

        incident.failure_count = 20
        db_session.commit()

        body = client.get(f"/api/incidents/{incident.id}/diagnosis").json()
        assert body["is_stale"] is True

    def test_deleting_an_incident_removes_its_diagnoses(
        self, client, db_session, incident, stub_provider
    ):
        """A diagnosis of a deleted incident has no meaning."""
        stub_provider((output(), "model-x"))
        client.post(f"/api/incidents/{incident.id}/diagnose")

        endpoint_id = incident.endpoint_id
        db_session.delete(db_session.get(Endpoint, endpoint_id))
        db_session.commit()

        from app.models import Diagnosis

        assert db_session.query(Diagnosis).count() == 0

    def test_no_stored_credentials_are_exposed(self, client, incident, stub_provider):
        stub_provider((output(), "model-x"))
        text = client.post(f"/api/incidents/{incident.id}/diagnose").text.lower()
        assert "authorization" not in text
        assert "header" not in text
