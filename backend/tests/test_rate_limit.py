"""Tests for rate limiting."""

import threading

import httpx
import pytest
from fastapi import HTTPException

from app.main import app
from app.monitoring import get_http_client
from app.rate_limit import FixedWindowLimiter, enforce
from app.routers.endpoints import check_limiter
from app.routers.incidents import diagnose_limiter


@pytest.fixture
def mock_http():
    """Serve the manual-check route a mock transport instead of the network."""

    def install(handler):
        async def override():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as mock_client:
                yield mock_client

        app.dependency_overrides[get_http_client] = override

    yield install
    app.dependency_overrides.pop(get_http_client, None)


@pytest.fixture
def tighten(monkeypatch):
    """Lower a limiter's ceiling for one test and restore it afterwards.

    Assigning to `limiter.limit` directly would leak the lower ceiling into
    every later test in the session, since the limiters are module-level
    singletons. The autouse fixture in conftest resets their counters but not
    their configuration, so this restores it through monkeypatch.
    """

    def apply(limiter, limit: int):
        monkeypatch.setattr(limiter, "limit", limit)
        limiter.reset()

    return apply


class TestFixedWindowLimiter:
    def test_calls_within_the_limit_are_allowed(self):
        limiter = FixedWindowLimiter(limit=3, window_seconds=60)
        assert [limiter.check("a")[0] for _ in range(3)] == [True, True, True]

    def test_the_call_past_the_limit_is_refused(self):
        limiter = FixedWindowLimiter(limit=3, window_seconds=60)
        for _ in range(3):
            limiter.check("a")
        allowed, retry_after = limiter.check("a")

        assert allowed is False
        assert retry_after > 0

    def test_keys_have_separate_allowances(self):
        """One caller must not be able to exhaust another's allowance."""
        limiter = FixedWindowLimiter(limit=2, window_seconds=60)
        limiter.check("a")
        limiter.check("a")

        assert limiter.check("a")[0] is False
        assert limiter.check("b")[0] is True

    def test_the_window_resets(self):
        """A zero-length window means every call starts a fresh one.

        Tested by making the window effectively expired rather than by
        sleeping, so the suite does not spend real time proving arithmetic.
        """
        limiter = FixedWindowLimiter(limit=1, window_seconds=0)
        assert limiter.check("a")[0] is True
        assert limiter.check("a")[0] is True

    def test_retry_after_is_never_zero_while_refusing(self):
        """A Retry-After of 0 would invite an immediate retry that also fails."""
        limiter = FixedWindowLimiter(limit=1, window_seconds=60)
        limiter.check("a")
        allowed, retry_after = limiter.check("a")

        assert allowed is False
        assert retry_after >= 1

    def test_reset_clears_every_counter(self):
        limiter = FixedWindowLimiter(limit=1, window_seconds=60)
        limiter.check("a")
        assert limiter.check("a")[0] is False

        limiter.reset()
        assert limiter.check("a")[0] is True

    def test_concurrent_calls_do_not_lose_increments(self):
        """The counter must hold under the thread pool that serves requests.

        FastAPI runs synchronous routes in a worker thread, so two requests
        can enter this code at once. Without the lock, the read-modify-write
        of the counter would lose increments and the limiter would permit more
        than its limit - failing exactly when load is highest, which is when
        it is needed.
        """
        limiter = FixedWindowLimiter(limit=50, window_seconds=60)
        allowed: list[bool] = []
        lock = threading.Lock()

        def worker():
            result = limiter.check("shared")[0]
            with lock:
                allowed.append(result)

        threads = [threading.Thread(target=worker) for _ in range(100)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # Exactly the limit must be granted: no more, and no fewer.
        assert sum(allowed) == 50


class TestEnforce:
    def test_allows_within_the_limit(self):
        limiter = FixedWindowLimiter(limit=2, window_seconds=60)
        enforce(limiter, "a")
        enforce(limiter, "a")  # Neither raises.

    def test_raises_429_with_a_retry_after_header(self):
        limiter = FixedWindowLimiter(limit=1, window_seconds=60, name="widgets")
        enforce(limiter, "a")

        with pytest.raises(HTTPException) as caught:
            enforce(limiter, "a")

        assert caught.value.status_code == 429
        assert caught.value.headers["Retry-After"]

    def test_the_message_states_the_actual_limit(self):
        """So an operator can tell whether to wait or raise the setting.

        "Too many requests" alone does not distinguish a limit that is working
        from one that is set too low.
        """
        limiter = FixedWindowLimiter(limit=7, window_seconds=60, name="widgets")
        for _ in range(7):
            enforce(limiter, "a")

        with pytest.raises(HTTPException) as caught:
            enforce(limiter, "a")

        assert "7 widgets" in caught.value.detail


class TestManualCheckIsLimited:
    def test_the_limit_applies_to_the_check_route(
        self, client, valid_payload, mock_http, tighten
    ):
        """An unbounded check route is a way to direct traffic at a third party."""
        mock_http(lambda request: httpx.Response(200))
        created = client.post("/api/endpoints", json=valid_payload).json()
        tighten(check_limiter, 3)

        statuses = [
            client.post(f"/api/endpoints/{created['id']}/check").status_code
            for _ in range(4)
        ]

        assert statuses[:3] == [201, 201, 201]
        assert statuses[3] == 429

    def test_the_refusal_carries_retry_after(
        self, client, valid_payload, mock_http, tighten
    ):
        mock_http(lambda request: httpx.Response(200))
        created = client.post("/api/endpoints", json=valid_payload).json()
        tighten(check_limiter, 1)

        client.post(f"/api/endpoints/{created['id']}/check")
        response = client.post(f"/api/endpoints/{created['id']}/check")

        assert response.status_code == 429
        assert int(response.headers["Retry-After"]) >= 1


class TestDiagnoseIsLimited:
    def test_the_limit_applies_before_the_provider_is_called(
        self, client, db_session, monkeypatch, tighten
    ):
        """The point of this limit is to bound spending.

        So the refusal must happen without a provider call, which is asserted
        by counting them.
        """
        from app.models import Endpoint, Incident
        from app.routers import incidents as incidents_router
        from .conftest import REFERENCE_NOW

        from datetime import timedelta

        endpoint = Endpoint(name="E", url="https://api.example.com/x")
        db_session.add(endpoint)
        db_session.commit()
        incident = Incident(
            endpoint_id=endpoint.id,
            title="t",
            started_at=REFERENCE_NOW - timedelta(minutes=5),
            last_failure_at=REFERENCE_NOW,
            failure_count=3,
        )
        db_session.add(incident)
        db_session.commit()

        calls: list[int] = []

        def fake_diagnose(evidence, *, provider_client=None, client=None):
            calls.append(1)
            from app.diagnosis import DiagnosisUnavailable

            return DiagnosisUnavailable(reason="disabled", detail="off")

        monkeypatch.setattr(
            incidents_router.diagnosis_service, "diagnose", fake_diagnose
        )

        tighten(diagnose_limiter, 2)

        for _ in range(2):
            client.post(f"/api/incidents/{incident.id}/diagnose")
        refused = client.post(f"/api/incidents/{incident.id}/diagnose")

        assert refused.status_code == 429
        # Two attempts reached the provider; the third did not.
        assert len(calls) == 2

    def test_an_unknown_incident_does_not_consume_allowance(self, client, tighten):
        """Otherwise allowance could be spent by guessing incident ids."""
        tighten(diagnose_limiter, 2)

        for _ in range(5):
            assert client.post("/api/incidents/9999/diagnose").status_code == 404
