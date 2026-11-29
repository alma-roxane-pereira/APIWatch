"""Tests for AI incident diagnosis.

Every test here runs offline. The provider client is injected, so nothing
reaches the network: a test that called a real model would be slow,
non-deterministic, and would cost money every time the suite ran.

The most important tests in this file are the ones in TestEvidencePrivacy.
They are the only mechanical guarantee that stored credentials cannot leave
the system through this feature, and they are written to fail if a future
field addition widens the payload.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import diagnosis
from app.config import settings
from app.diagnosis import (
    DiagnosisOutput,
    DiagnosisUnavailable,
    build_evidence,
    diagnose,
    is_stale,
    render_evidence,
)
from app.models import (
    Endpoint,
    ErrorType,
    HealthStatus,
    Incident,
    IncidentStatus,
    MonitoringResult,
)

from .conftest import REFERENCE_NOW as NOW

SECRET_TOKEN = "sk-live-do-not-leak-4f9a2b7c"
SECRET_BODY = "grant_type=password&client_secret=hunter2-also-secret"


@pytest.fixture
def endpoint_with_secrets(db_session):
    """An endpoint carrying credentials in every field that can hold one.

    Deliberately stuffed with recognisable secrets so that a leak into the
    diagnosis payload is detectable by searching for them, rather than by
    reasoning about which fields the code happens to read.
    """
    item = Endpoint(
        name="Payment API",
        url=f"https://user:{SECRET_TOKEN}@api.example.com/v2/pay?api_key={SECRET_TOKEN}",
        method="POST",
        headers={"Authorization": f"Bearer {SECRET_TOKEN}", "X-Api-Key": SECRET_TOKEN},
        request_body=SECRET_BODY,
        expected_status_codes=[200, 201],
        latency_threshold_ms=800,
        timeout_seconds=10,
        interval_seconds=60,
    )
    db_session.add(item)
    db_session.commit()
    return item


@pytest.fixture
def incident(db_session, endpoint_with_secrets):
    """A resolved incident with a mixed failure run and a healthy baseline."""
    record = Incident(
        endpoint_id=endpoint_with_secrets.id,
        title="Payment API is returning a server error",
        status=IncidentStatus.RESOLVED,
        error_type=ErrorType.HTTP_SERVER_ERROR,
        started_at=NOW - timedelta(minutes=10),
        last_failure_at=NOW - timedelta(minutes=2),
        resolved_at=NOW - timedelta(minutes=1),
        failure_count=4,
    )
    db_session.add(record)

    # Two healthy checks before, with latency climbing: the signal that
    # distinguishes saturation from a flat rejection.
    db_session.add_all(
        [
            MonitoringResult(
                endpoint_id=endpoint_with_secrets.id,
                status_code=200,
                response_time_ms=120.0,
                result=HealthStatus.OPERATIONAL,
                checked_at=NOW - timedelta(minutes=14),
            ),
            MonitoringResult(
                endpoint_id=endpoint_with_secrets.id,
                status_code=200,
                response_time_ms=640.0,
                result=HealthStatus.OPERATIONAL,
                checked_at=NOW - timedelta(minutes=12),
            ),
        ]
    )

    for offset in (10, 8, 6, 2):
        db_session.add(
            MonitoringResult(
                endpoint_id=endpoint_with_secrets.id,
                status_code=503,
                response_time_ms=90.0,
                result=HealthStatus.FAILED,
                error_type=ErrorType.HTTP_SERVER_ERROR,
                error_detail="HTTP 503 is not an expected status",
                checked_at=NOW - timedelta(minutes=offset),
            )
        )

    db_session.add(
        MonitoringResult(
            endpoint_id=endpoint_with_secrets.id,
            status_code=200,
            response_time_ms=150.0,
            result=HealthStatus.OPERATIONAL,
            checked_at=NOW - timedelta(minutes=1),
        )
    )
    db_session.commit()
    return record


def stub_client(parsed=None, *, raises=None, stop_reason=None, model="test-model"):
    """A stand-in for the provider client.

    Mirrors only the call path the code uses, `beta.messages.parse`, so a
    change to that path breaks these tests rather than passing against a stub
    that no longer resembles the real client.
    """
    captured: dict = {}

    def parse(**kwargs):
        captured.update(kwargs)
        if raises is not None:
            raise raises
        return SimpleNamespace(
            parsed_output=parsed,
            stop_reason=stop_reason,
            model=model,
            usage=SimpleNamespace(input_tokens=1200, output_tokens=300),
        )

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(parse=parse)))
    client.captured = captured  # type: ignore[attr-defined]
    return client


def valid_output() -> DiagnosisOutput:
    return DiagnosisOutput(
        probable_cause="The service is rejecting requests with 503 while a dependency is unavailable.",
        category="service_overloaded",
        confidence="medium",
        reasoning="Four consecutive 503 responses at normal latency, preceded by latency rising from 120ms to 640ms.",
        recommended_actions=["Check the dependency's health", "Review error rates upstream"],
        needs_more_data=False,
    )


class TestEvidencePrivacy:
    """The model must never receive a stored credential.

    These are the tests that matter most in this file. The endpoint fixture
    carries a recognisable token in its headers, its request body, its URL
    userinfo and its URL query string, which are the four places a credential
    realistically lives. Each test searches the rendered payload for it.
    """

    def test_the_secret_appears_nowhere_in_the_evidence(self, db_session, incident):
        """The decisive test: search the whole payload for the token."""
        rendered = render_evidence(build_evidence(db_session, incident))
        assert SECRET_TOKEN not in rendered

    def test_the_secret_appears_nowhere_in_the_raw_payload(self, db_session, incident):
        """Checked on the structure too, not only the rendered string.

        The renderer could hide a field by not printing it while the structure
        still carried it, and a later change to the renderer would then
        silently start leaking.
        """
        evidence = build_evidence(db_session, incident)
        assert SECRET_TOKEN not in repr(evidence)
        assert SECRET_BODY not in repr(evidence)

    def test_headers_are_not_included_at_all(self, db_session, incident):
        evidence = build_evidence(db_session, incident)
        assert "headers" not in evidence["endpoint"]
        assert "Authorization" not in repr(evidence)

    def test_the_request_body_is_not_included(self, db_session, incident):
        evidence = build_evidence(db_session, incident)
        assert "request_body" not in evidence["endpoint"]
        assert "hunter2" not in repr(evidence)

    def test_the_url_is_sanitized(self, db_session, incident):
        """Userinfo and the query string are both stripped.

        Both routinely carry tokens, and the host and path are what the
        diagnosis actually needs.
        """
        evidence = build_evidence(db_session, incident)
        url = evidence["endpoint"]["url"]

        # The userinfo is removed outright and the query string is replaced
        # with a marker rather than dropped, so a reader can tell that
        # parameters existed without seeing their values.
        assert url == "https://api.example.com/v2/pay?<redacted>"
        assert SECRET_TOKEN not in url
        assert "@" not in url

    def test_the_endpoint_payload_is_an_allowlist(self, db_session, incident):
        """The exact set of endpoint fields sent is pinned.

        This test fails whenever the payload gains a field, which is the
        point: adding a column to Endpoint must not silently widen what is
        sent to a third party. A failure here is a prompt to decide, not a
        bug to paper over.
        """
        evidence = build_evidence(db_session, incident)
        assert set(evidence["endpoint"]) == {
            "name",
            "url",
            "method",
            "expected_status_codes",
            "latency_threshold_ms",
            "timeout_seconds",
            "check_interval_seconds",
        }

    def test_error_detail_is_truncated(self, db_session, endpoint_with_secrets):
        """Detail text comes from the monitored service, so it is capped."""
        record = Incident(
            endpoint_id=endpoint_with_secrets.id,
            title="x",
            started_at=NOW - timedelta(minutes=5),
            last_failure_at=NOW,
            failure_count=1,
        )
        db_session.add(record)
        db_session.add(
            MonitoringResult(
                endpoint_id=endpoint_with_secrets.id,
                status_code=500,
                response_time_ms=10.0,
                result=HealthStatus.FAILED,
                error_type=ErrorType.HTTP_SERVER_ERROR,
                error_detail="A" * 5000,
                checked_at=NOW - timedelta(minutes=4),
            )
        )
        db_session.commit()

        evidence = build_evidence(db_session, record)
        detail = evidence["checks_during_the_incident"][0]["error_detail"]
        assert len(detail) <= diagnosis.MAX_DETAIL_CHARS


class TestEvidenceContent:
    def test_includes_the_failures_within_the_window(self, db_session, incident):
        evidence = build_evidence(db_session, incident)
        assert evidence["checks_sampled"] == 5  # four failures and the recovery
        assert evidence["error_type_counts"] == {ErrorType.HTTP_SERVER_ERROR: 4}

    def test_includes_a_baseline_from_before_the_incident(self, db_session, incident):
        """Without it, rising latency before the failure is invisible.

        That slope is what separates a saturated service from one flatly
        rejecting requests, so the baseline is evidence, not context.
        """
        evidence = build_evidence(db_session, incident)
        before = evidence["checks_before_the_incident"]
        assert [item["response_time_ms"] for item in before] == [120.0, 640.0]

    def test_times_are_relative_to_the_incident_start(self, db_session, incident):
        """Offsets, not wall-clock times.

        The model reasons about ordering and spacing, and a prompt with no
        absolute dates is byte-identical across runs, which keeps results
        comparable.
        """
        evidence = build_evidence(db_session, incident)
        assert evidence["checks_during_the_incident"][0]["at"] == "+0s"
        assert all(
            ":" not in item["at"] for item in evidence["checks_during_the_incident"]
        )

    def test_reports_when_the_sample_was_truncated(self, db_session, endpoint_with_secrets):
        record = Incident(
            endpoint_id=endpoint_with_secrets.id,
            title="x",
            started_at=NOW - timedelta(hours=2),
            last_failure_at=NOW,
            failure_count=10,
        )
        db_session.add(record)
        for index in range(10):
            db_session.add(
                MonitoringResult(
                    endpoint_id=endpoint_with_secrets.id,
                    status_code=500,
                    response_time_ms=10.0,
                    result=HealthStatus.FAILED,
                    error_type=ErrorType.HTTP_SERVER_ERROR,
                    checked_at=NOW - timedelta(hours=1) + timedelta(seconds=index),
                )
            )
        db_session.commit()

        evidence = build_evidence(db_session, record, max_checks=3)
        assert evidence["checks_sampled"] == 3
        assert evidence["checks_truncated"] is True
        assert "only the first 3 checks" in render_evidence(evidence)

    def test_survives_a_deleted_endpoint(self, db_session, incident):
        """The checks are still evidence even with no endpoint to describe."""
        db_session.query(Endpoint).delete()
        db_session.commit()

        evidence = build_evidence(db_session, incident)
        assert "deleted" in evidence["endpoint"]["note"].lower()


class TestGracefulDegradation:
    """Every provider failure must be a reported outcome, never an exception.

    A monitoring tool whose request handler raises because its analysis
    provider is rate limited is a worse monitoring tool than one that says so.
    """

    def test_no_credentials_is_reported_not_raised(self, db_session, incident, monkeypatch):
        monkeypatch.setattr(diagnosis, "build_client", lambda: None)
        result = diagnose(build_evidence(db_session, incident))

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "no_credentials"
        assert result.is_retryable is False

    def test_a_real_client_with_no_credential_reports_no_credentials(
        self, db_session, incident, monkeypatch
    ):
        """Exercise the genuine no-credential path, not a stub of it.

        The test above monkeypatches build_client to return None, which proves
        the branch works but says nothing about whether build_client actually
        returns None when there is no credential. It did not: the SDK
        constructor resolves credentials lazily and succeeds without one, so
        the failure surfaced at call time as a bare TypeError and was reported
        as "invalid_response" - the least useful message for the most common
        situation. The stub hid exactly the thing that was broken.

        This test removes the environment variables and calls the real
        build_client, so the detection itself is under test.
        """
        pytest.importorskip("anthropic")

        for variable in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_PROFILE",
        ):
            monkeypatch.delenv(variable, raising=False)

        assert diagnosis.build_client() is None

        result = diagnose(build_evidence(db_session, incident))
        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "no_credentials"
        assert "ANTHROPIC_API_KEY" in result.detail

    def test_a_credential_type_error_at_call_time_is_reported_as_such(
        self, db_session, incident
    ):
        """The second half of the same fault.

        If a credential vanishes between the check and the call, the SDK
        raises a bare TypeError mentioning authentication. That must still be
        reported as a credential problem rather than as a malformed response.
        """
        client = stub_client(
            raises=TypeError(
                "Could not resolve authentication method. Expected one of "
                "api_key, auth_token, or credentials to be set."
            )
        )
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "no_credentials"

    def test_an_unrelated_type_error_is_not_mislabelled(self, db_session, incident):
        """A genuine programming error must not be reported as a missing key.

        Otherwise a bug in the request construction would send a developer
        looking for a credential that was never the problem.
        """
        client = stub_client(raises=TypeError("unexpected keyword argument"))
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "invalid_response"

    def test_disabled_by_configuration(self, db_session, incident, monkeypatch):
        monkeypatch.setattr(settings, "diagnosis_enabled", False)
        result = diagnose(build_evidence(db_session, incident))

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "disabled"

    @pytest.mark.parametrize(
        "exception_name,expected_reason,retryable",
        [
            ("AuthenticationError", "no_credentials", False),
            ("PermissionDeniedError", "no_credentials", False),
            ("RateLimitError", "rate_limited", True),
            ("APITimeoutError", "timeout", True),
            ("APIConnectionError", "network_error", True),
        ],
    )
    def test_provider_failures_map_to_reasons(
        self, db_session, incident, exception_name, expected_reason, retryable
    ):
        """Each failure class is reported as its own cause.

        A single broad handler would collapse "your key is wrong", which needs
        a configuration change, into "try again later", which would never
        work.
        """
        anthropic = pytest.importorskip("anthropic")
        exception_class = getattr(anthropic, exception_name)

        # These SDK exceptions take different constructor arguments, so each is
        # built through __new__ to avoid coupling the test to those signatures.
        instance = exception_class.__new__(exception_class)
        Exception.__init__(instance, "simulated")

        client = stub_client(raises=instance)
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == expected_reason
        assert result.is_retryable is retryable

    def test_an_unexpected_exception_is_contained(self, db_session, incident):
        client = stub_client(raises=RuntimeError("something unforeseen"))
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "invalid_response"

    def test_a_refusal_is_reported(self, db_session, incident):
        """Checked before the content, which is empty on a refusal."""
        client = stub_client(parsed=None, stop_reason="refusal")
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "refused"

    def test_a_missing_structured_output_is_reported(self, db_session, incident):
        client = stub_client(parsed=None)
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert isinstance(result, DiagnosisUnavailable)
        assert result.reason == "invalid_response"


class TestSuccessfulDiagnosis:
    def test_returns_the_parsed_output_and_the_model_used(self, db_session, incident):
        client = stub_client(parsed=valid_output(), model="model-that-answered")
        result = diagnose(build_evidence(db_session, incident), client=client)

        assert not isinstance(result, DiagnosisUnavailable)
        parsed, model_used = result
        assert parsed.category == "service_overloaded"
        assert model_used == "model-that-answered"

    def test_the_model_that_answered_is_recorded_not_the_one_requested(
        self, db_session, incident
    ):
        """A server-side fallback must be visible in the record.

        If the provider declines on the requested model and another answers,
        attributing the answer to the requested model would be wrong.
        """
        client = stub_client(parsed=valid_output(), model="the-fallback-model")
        _, model_used = diagnose(build_evidence(db_session, incident), client=client)
        assert model_used == "the-fallback-model"

    def test_the_request_carries_the_schema_and_the_system_prompt(
        self, db_session, incident
    ):
        client = stub_client(parsed=valid_output())
        diagnose(build_evidence(db_session, incident), client=client)

        sent = client.captured
        assert sent["output_format"] is DiagnosisOutput
        assert sent["system"] == diagnosis.SYSTEM_PROMPT
        assert sent["model"] == settings.diagnosis_model
        assert sent["output_config"]["effort"] == settings.diagnosis_effort

    def test_the_request_contains_no_secret(self, db_session, incident):
        """The privacy guarantee, asserted on what is actually transmitted.

        The evidence tests check the payload; this one checks every argument
        of the outbound call, so a secret could not arrive through the system
        prompt or another parameter either.
        """
        client = stub_client(parsed=valid_output())
        diagnose(build_evidence(db_session, incident), client=client)

        assert SECRET_TOKEN not in repr(client.captured)
        assert SECRET_BODY not in repr(client.captured)


class TestOutputValidation:
    def test_blank_recommended_actions_are_dropped(self):
        output = DiagnosisOutput(
            probable_cause="x",
            category="unknown",
            confidence="low",
            reasoning="y",
            recommended_actions=["Check the logs", "   ", ""],
            needs_more_data=True,
        )
        assert output.recommended_actions == ["Check the logs"]

    def test_an_entirely_blank_action_list_is_rejected(self):
        with pytest.raises(ValueError, match="no usable text"):
            DiagnosisOutput(
                probable_cause="x",
                category="unknown",
                confidence="low",
                reasoning="y",
                recommended_actions=["  "],
                needs_more_data=True,
            )

    def test_an_unknown_category_is_rejected(self):
        """The category is a closed set, so it can be filtered and counted."""
        with pytest.raises(ValueError):
            DiagnosisOutput(
                probable_cause="x",
                category="gremlins",
                confidence="low",
                reasoning="y",
                recommended_actions=["Check"],
                needs_more_data=False,
            )

    def test_more_than_five_actions_is_rejected(self):
        with pytest.raises(ValueError):
            DiagnosisOutput(
                probable_cause="x",
                category="unknown",
                confidence="low",
                reasoning="y",
                recommended_actions=[f"Step {n}" for n in range(6)],
                needs_more_data=False,
            )


class TestStaleness:
    """A diagnosis is reused unless the incident has changed underneath it.

    The call costs money and is not deterministic, so re-running it on an
    unchanged incident buys a differently worded version of the same answer.
    """

    def test_an_unchanged_incident_is_not_stale(self, db_session, incident):
        assert is_stale(incident, NOW, incident.failure_count) is False

    def test_more_failures_makes_it_stale(self, db_session, incident):
        assert is_stale(incident, NOW, incident.failure_count - 1) is True

    def test_recovery_after_the_diagnosis_makes_it_stale(self, db_session, incident):
        """The recovery is itself evidence the model did not have."""
        diagnosed_at = incident.resolved_at - timedelta(minutes=1)
        assert is_stale(incident, diagnosed_at, incident.failure_count) is True

    def test_recovery_before_the_diagnosis_does_not(self, db_session, incident):
        diagnosed_at = incident.resolved_at + timedelta(minutes=1)
        assert is_stale(incident, diagnosed_at, incident.failure_count) is False

    def test_elapsed_time_alone_does_not_make_it_stale(self, db_session, incident):
        """An unchanged incident produces identical evidence a month later.

        Tested on an ongoing incident, because on a resolved one the recovery
        is itself a change and would make an old diagnosis stale for a reason
        that has nothing to do with elapsed time. The first version of this
        test used the resolved fixture and so asserted the opposite of the
        correct behaviour.
        """
        incident.resolved_at = None
        incident.status = IncidentStatus.OPEN

        long_ago = NOW - timedelta(days=30)
        assert is_stale(incident, long_ago, incident.failure_count) is False
